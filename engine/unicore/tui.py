"""Optional full-screen terminal. Engine and permission policy remain authoritative.

One worker runs a turn. UI mutations are dispatched onto the application's loop;
shutdown waits for that worker before the caller closes its session store.
"""
from collections import deque
import json
import os
import sqlite3
import shlex
import threading
import re
import time

from .safe_cwidth import install as _install_safe_cwidth
_install_safe_cwidth()   # measure character width with the stdlib, never wcwidth's crashing C part (Windows)

from .claude_ui import ClaudeExperimentalUI
from .input_keys import install as _install_input_keys
from .provider_explain import explain as _explain_provider
from .navigation_ui import NavigationUI
_install_input_keys()          # Shift+Enter sequences → F20 (a new line in the input)
from .label_ui import LabelUI
from .goal_run_ui import GoalRunUI
from .sessions import SessionStoreError
from .commands import CommandContext, LocalCommandError, parse_local_command, command_help, command_completer, effort_status
from .tool_labels import TURN_LIMIT_NOTICE, CONTINUE_WORD

from .terminal_ui import THEMES, clean, fit, cells, learning_reply, is_learning_command


def _regular_on_fill(rules, page):
    """Letters on a filled plaque (the mode pill, «УЛЬТРА», a focused button, a counter) are drawn regular, not
    bold: the macOS Terminal draws bold as a heavier face, and on a bright fill it comes out fat and smeared.
    The fill itself is the emphasis. Bold stays for plain text on the page."""
    def channels(color):
        return [int(color[i:i + 2], 16) for i in (1, 3, 5)]

    def filled(color):
        try:
            return max(abs(a - b) for a, b in zip(channels(color), channels(page))) > 40
        except (ValueError, IndexError):
            return False
    out = {}
    for name, value in rules.items():
        parts = value.split()
        fill = next((part[3:] for part in parts if part.startswith('bg:#')), None)
        if fill and 'bold' in parts and filled(fill):
            parts = [part for part in parts if part != 'bold']
        out[name] = ' '.join(parts)
    return out


def button(text, handler=None):
    """A plaque: the label on a filled band, no < > around it (the focused one in the accent colour)."""
    from prompt_toolkit.widgets import Button
    return Button(text, handler=handler, width=max(12, cells(text) + 4), left_symbol=' ', right_symbol=' ')


from prompt_toolkit.layout.processors import Processor, Transformation



def _color_depth():
    ""
    import os
    from prompt_toolkit.output import ColorDepth
    if os.environ.get('UNICORE_NO_COLOR') == '1':
        return ColorDepth.DEPTH_1_BIT
    if os.environ.get('COLORTERM', '').lower() in ('truecolor', '24bit'):
        return ColorDepth.DEPTH_24_BIT
    if os.environ.get('NO_COLOR'):
        term = os.environ.get('TERM', '')
        return ColorDepth.DEPTH_8_BIT if '256' in term or term.startswith(('xterm', 'screen', 'tmux')) else ColorDepth.DEPTH_4_BIT
    return None


def _mouse_wanted():
    """/settings «Мышь»: off gives selection and copy back to the terminal (phones, terminals without OSC 52)."""
    import os
    if os.environ.get('UNICORE_MOUSE') == '0':
        return False
    from . import runtime_settings
    return runtime_settings.get('mouse') is not False

CTRL_C_TWICE = 1.5   # seconds: a second Ctrl+C within them exits


class _Placeholder(Processor):
    """Quiet words in the empty input: what can be typed (and, while a task runs, that Enter queues)."""

    def __init__(self, tui):
        self.tui = tui

    def apply_transformation(self, ti):
        if ti.lineno != 0 or ti.document.text:
            return Transformation(ti.fragments)
        tui = self.tui
        if getattr(tui.state, 'busy', False):
            choices = ('Можно писать дальше — уйдёт после ответа', 'Можно писать дальше', '')
        else:
            choices = ('Сообщение агенту · / команды · @ файл · Enter — отправить, Shift+Enter — строка',
                       'Сообщение агенту · / команды · @ файл', '')
        room = (tui.app.output.get_size().columns if hasattr(tui, 'app') else 80) - 10      # frame, padding and «› »
        words = next(choice for choice in choices if cells(choice) <= room)
        return Transformation(list(ti.fragments) + [('class:composer.placeholder', words)])


def dialog(*, title='', body, buttons=None, stack_buttons=False, **kwargs):
    """Readable Russian labels; stack action buttons on narrow terminals."""
    from prompt_toolkit.widgets import Dialog, Box
    from prompt_toolkit.layout import HSplit, VSplit, DynamicContainer
    from prompt_toolkit.application import get_app
    from prompt_toolkit.layout.dimension import Dimension
    from .word_wrap import word_wrap
    word_wrap(body)                     # text in dialogs breaks between words, not inside them
    from .scrollbars import auto_scrollbars
    auto_scrollbars(body)               # a bar and arrows only where the text does not fit
    preferred = kwargs.pop("preferred_width", 90)
    kwargs.setdefault("width", Dimension(preferred=preferred))
    buttons = buttons or []
    if buttons:
        stack = HSplit(buttons)
        flows = {}

        def flow():
            """Buttons in as few rows as the terminal allows (one row when they fit), never one per row
            unless asked: a narrow window keeps room for the text above."""
            if stack_buttons:
                return stack
            room = get_app().output.get_size().columns - 10
            rows, current, used = [], [], 0
            for item in buttons:
                if current and used + 1 + item.width > room:
                    rows.append(current)
                    current, used = [], 0
                used += item.width + (1 if current else 0)
                current.append(item)
            rows.append(current)
            key = tuple(len(row) for row in rows)
            if key not in flows:
                flows[key] = HSplit([VSplit(row, padding=1) for row in rows])
            return flows[key]
        actions = DynamicContainer(flow)
        body = HSplit([body, Box(body=actions, padding_top=1, padding_bottom=1, padding_left=1, padding_right=1)],
                      width=Dimension(preferred=preferred))
    _enter_runs_primary(body, buttons)
    return Dialog(title=title, body=body, buttons=[], **kwargs)


MESSAGE_SHOWN = 700      # characters of a long message kept on screen; the agent gets all of it


def _shown_message(value):
    """A long message is shown by its beginning, so one pasted log does not push the whole dialogue away."""
    if len(value) <= MESSAGE_SHOWN + 200:
        return value
    head = value[:MESSAGE_SHOWN]
    cut = head.rfind('\n')
    head = head[:cut] if cut > MESSAGE_SHOWN // 2 else head
    return head.rstrip() + '\n… ещё ' + str(len(value) - len(head)) + ' символов — агент получил весь текст'


def _queue_take_back(tui):
    from .message_queue import take_back
    return take_back(tui)


def _exact_command(text):
    """A full command name or alias as typed (/mode, /yolo): Enter runs it, not a longer completion."""
    from .commands import COMMANDS
    return any(text == spec.name or text in spec.aliases for spec in COMMANDS)


# Buttons Enter on a list never presses by itself: they close, switch something off or remove data.
_NOT_PRIMARY = frozenset(('Отмена', 'Закрыть', 'Cancel', 'Удалить', 'Убрать копию', 'Выбрать Claude', 'Выключить',
                          'Включить', 'Личный стиль', 'История', 'Обновить', 'Обновить отображение', 'Конец', 'Начало',
                          'Refresh'))


def _enter_runs_primary(body, buttons):
    """In a dialog with a list, Enter on the highlighted row also presses the dialog's main button (Выбрать,
    Применить, Открыть…), as people expect; before, Enter only moved the radio mark and nothing happened.
    Lists that already bind Enter themselves (theme, permission mode, import) keep their own handler."""
    primary = next((b for b in buttons or () if getattr(b, 'text', None) not in _NOT_PRIMARY
                    and callable(getattr(b, 'handler', None))), None)
    if primary is None:
        return
    try:
        from prompt_toolkit.layout import walk, Window
        from prompt_toolkit.layout.containers import to_container
        from prompt_toolkit.keys import Keys
        windows = [w for w in walk(to_container(body)) if isinstance(w, Window)]
    except Exception:
        return
    for window in windows:
        bindings = getattr(window.content, 'key_bindings', None)
        if bindings is None or getattr(bindings, '_unicore_enter', False) or not hasattr(bindings, 'bindings'):
            continue
        enter = [b for b in bindings.bindings if tuple(b.keys) == (Keys.ControlM,)]
        is_list = any(tuple(b.keys) == (Keys.Down,) for b in bindings.bindings)
        if len(enter) != 1 or not is_list:
            continue
        select = enter[0].handler

        def press(event, select=select):
            select(event)
            primary.handler()
        bindings.add('enter')(press)
        bindings._unicore_enter = True


_NOT_A_COMMAND = object()     # TUI._route_command: the input is not a local command


IMPORT_SOURCES = (
    ('auto', 'Авто по расширению'), ('text', 'Текст / Markdown'),
    ('opencode', 'OpenCode JSON'), ('hermes', 'Hermes (NousResearch) JSONL'),
    ('claude-sdk', 'Claude SDK · сохранённый SessionMessage JSON'),
    ('codex-read', 'Codex · сохранённый thread/read JSON'),
)


def parse_import_command(command):
    """Explicit file import only; never invoke the source client or capture."""
    tokens = shlex.split(command)
    if not tokens or tokens[0] != '/import':
        raise ValueError('Ожидалась команда /import.')
    args = tokens[1:]
    if not args:
        return None
    source = 'auto'
    if args[0] == '--source':
        if len(args) != 3:
            raise ValueError('Формат: /import --source FORMAT PATH; путь с пробелами — в кавычках.')
        source, path = args[1:]
    elif len(args) == 1:
        path = args[0]
    else:
        raise ValueError('Укажите один путь; формат: /import [--source FORMAT] PATH.')
    if source not in dict(IMPORT_SOURCES) or not path or path.startswith('-'):
        raise ValueError('Неизвестный формат или флаг импорта. Выберите формат в /import.')
    return path, source





def _context_budget_error():
    from .engine import ContextBudgetError
    return ContextBudgetError


def context_budget_text(exc):
    """The context-window failure in plain words with the way out (never English, never a dead end)."""
    def k(value):
        return (str(round(value / 1000, 1)).rstrip('0').rstrip('.') + 'k') if isinstance(value, int) else '?'
    sent = ('Запрос не отправлен модели — ничего не выполнялось, ваше сообщение вернулось в поле ввода.'
            if exc.before_any_request else
            'Работа остановлена на середине: часть шагов этой задачи уже выполнена, следующий запрос не отправлен.')
    return ('Не помещается в окно модели: запрос ~' + k(exc.estimate) + ' + запас на ответ ' + k(exc.output) +
            ' > окно ' + k(exc.window) + '. ' + sent + ' Что сделать: /compact now — сжать историю; /new — новая '
            'сессия; /models — модель с окном побольше (или меньше max_output в профиле).')

class TUIState:
    """Bounded render state; no invented progress or durable-history replacement."""
    LIMIT = 160000

    def __init__(self):
        self._transcript = ''
        self._notes, self._note_cache = [], None   # character offsets where interface notices start
        self._ui, self._ui_cache = [], None        # ... and where lines drawn by the interface start (steps, thoughts)
        self.lock = threading.RLock()              # the answer is written by a worker, the buttons by the interface
        self.workflow = deque(maxlen=100)
        self.children = {}
        self.turn_children = set()
        self.busy = False
        self.closing = False
        self.streamed = False

    @property
    def transcript(self):
        return self._transcript

    @transcript.setter
    def transcript(self, value):
        self._transcript, self._notes, self._note_cache = value, [], None
        # A dialogue put back whole (after a model switch): its step lines are recognised by their look.
        from .transcript_style import STEP
        self._ui, self._ui_cache, at = [], None, 0
        for line in value.split('\n'):
            if line.startswith(STEP):
                self._ui.append(at)
            at += len(line) + 1

    @staticmethod
    def _line_starts(text, base):
        """Offsets (from `base`) where the non-empty lines of `text` start."""
        starts, at = [], 0
        for line in text.split('\n'):
            if line:
                starts.append(base + at)
            at += len(line) + 1
        return starts

    def rewrite_tail(self, start, tail):
        """Put `tail` in place of everything from `start` (table columns straightened): the lines stay the
        same lines, so the marks keep their line."""
        with self.lock:
            old = self._transcript[start:]
            if old.count('\n') != tail.count('\n'):
                return False
            base = self._transcript.count('\n', 0, start)
            numbers = sorted(number - base for number in self.ui_lines() if number >= base)
            offsets, at = [], 0
            for line in tail.split('\n'):
                offsets.append(start + at)
                at += len(line) + 1
            first = self._transcript.rfind('\n', 0, start) + 1
            keep = [offset for offset in self._ui if offset < first]
            self._ui = keep + [offsets[number] if number or first == start else first for number in numbers if number < len(offsets)]
            self._transcript = self._transcript[:start] + tail
            self._note_cache = self._ui_cache = None
            return True

    def append(self, text, note=False, ui=False):
        with self.lock:
            return self._append(text, note, ui)

    def _append(self, text, note, ui):
        text = clean(text)
        start = len(self._transcript) + len(text) - len(text.lstrip('\n'))
        if ui:
            self._ui += self._line_starts(text, len(self._transcript))
            self._ui_cache = None
        joined = self._transcript + text
        cut = max(0, len(joined) - self.LIMIT)
        if note and text.strip():
            self._notes.append(start)
        if cut:
            self._notes = [offset - cut for offset in self._notes if offset - cut >= 0]
            self._ui = [offset - cut for offset in self._ui if offset - cut >= 0]
            self._ui_cache = None
        self._transcript = joined[cut:]
        self._note_cache = None

    def _splice(self, at, end, new, ui):
        """Put `new` in place of [at, end); the marks after it move, the marks inside it are replaced."""
        delta = len(new) - (end - at)
        self._transcript = self._transcript[:at] + new + self._transcript[end:]
        self._notes = [offset + delta if offset >= end else offset for offset in self._notes if not at < offset < end]
        self._ui = ([offset for offset in self._ui if offset < at] + (self._line_starts(new, at) if ui else [])
                    + [offset + delta for offset in self._ui if offset >= end])
        self._note_cache = self._ui_cache = None

    def replace_last(self, old, new, ui=False, at=None):
        """Put `new` in place of the last `old` (a step that finished) — or of the `old` that starts at offset
        `at`; False if it is no longer in the dialogue."""
        with self.lock:
            text = self._transcript
            if not old:
                return False
            if at is None or not text.startswith(old, at):
                at = text.rfind(old)
            if at < 0:
                return False
            self._splice(at, at + len(old), clean(new), ui)
            return True

    def insert_after_line(self, anchor, block, ui=False):
        """Insert `block` (whole lines) right under the last line that contains `anchor`."""
        with self.lock:
            text = self._transcript
            at = text.rfind(anchor)
            if at < 0:
                return False
            end = text.find('\n', at)
            if end < 0:
                self._append('\n' + block.rstrip('\n'), False, ui)
                return True
            self._splice(end + 1, end + 1, clean(block), ui)
            return True

    def gap(self, blank=1):
        """End the dialogue with exactly `blank` empty lines before the next block (none at the very top)."""
        text = self._transcript
        if not text.strip():
            return
        have = len(text) - len(text.rstrip('\n'))
        if have < blank + 1:
            self.append('\n' * (blank + 1 - have))

    def _lines_of(self, offsets):
        text, lines, last, line = self._transcript, set(), 0, 0
        for offset in sorted(offsets):
            line += text.count('\n', last, offset)
            last = offset
            lines.add(line)
        return frozenset(lines)

    def note_lines(self):
        """Line numbers of the dialogue where a notice of the interface starts (see transcript_style.analyze)."""
        if self._note_cache is None:
            self._note_cache = self._lines_of(self._notes)
        return self._note_cache

    def ui_lines(self):
        """Line numbers drawn by the interface itself (steps, the thoughts button): an answer line that merely
        looks like one («  ✓ тесты проходят») is not in this set and stays part of the answer."""
        if self._ui_cache is None:
            self._ui_cache = self._lines_of(self._ui)
        return self._ui_cache

    def line_offset(self, number):
        """The character offset where dialogue line `number` starts."""
        at = 0
        for _ in range(number):
            at = self._transcript.find('\n', at) + 1
            if at == 0:
                return len(self._transcript)
        return at


from .draft_ui import DraftMixin
from .editor_ui import ExternalEditorUI
from .diff_ui import DiffUI
from .shelf_ui import ShelfUI
from .attachment_ui import AttachmentUI
from .view_ui import ViewMixin, KEYS_HELP, QUIET_DRAFT
from .office_offer import OfficeOfferMixin
from .questions import QuestionsMixin
from .banner_ui import AnnounceMixin
from .import_picker_ui import ImportPickerUI, import_subcommand
from .models_ui import ModelsUI

class FullScreenTerminal(ViewMixin, AnnounceMixin, OfficeOfferMixin, QuestionsMixin, ImportPickerUI, ModelsUI, ShelfUI, DiffUI, ExternalEditorUI, LabelUI, AttachmentUI, DraftMixin, GoalRunUI, NavigationUI, ClaudeExperimentalUI):
    @property
    def picker(self):
        return getattr(self, '_picker', None)

    @picker.setter
    def picker(self, value):
        if value is not getattr(self, 'handoff_dialog', None):
            self.handoff_host = None
            self.handoff_dialog = None
            self.handoff_rendered = False
        if value is not getattr(self, 'route_consent', None):
            self.route_consent = None
            self.route_consent_rendered = False
            self.route_target = None
        if value is not getattr(self, 'recovery_consent', None):
            self.recovery_consent = None
            self.recovery_consent_rendered = False
        if hasattr(self, 'recovery_text'):
            self.recovery_text.text = ''
            del self.recovery_text
        if value is None:
            self.recovery_rows = {}
            self.action_rows = {}
            self.journal_row = {}
        if value is not getattr(self, 'journal_consent', None):
            self.journal_consent = None
            self.journal_consent_rendered = False
        self.recovery_generation = getattr(self, 'recovery_generation', 0) + 1
        self._picker = value

    def _key_bindings(self):
        """Every key of the main screen (input, dialogue, reading mode, dialogs); returns (keys, normal)."""
        from prompt_toolkit.application import Application
        from prompt_toolkit.layout.menus import CompletionsMenu
        from prompt_toolkit.filters import Condition, has_focus
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout, HSplit, VSplit, Window, DynamicContainer, ConditionalContainer, FloatContainer, Float, WindowAlign
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension
        from prompt_toolkit.styles import DynamicStyle
        from prompt_toolkit.widgets import TextArea, Frame, Dialog, Button, Box
        from prompt_toolkit.output import ColorDepth
        keys = KeyBindings()
        normal = Condition(lambda: self.pending is None and self.picker is None)

        @keys.add('enter', filter=has_focus(self.editor) & normal)
        def send(event):
            value = self.editor.text
            buffer = self.editor.buffer
            if not value.strip():
                from . import message_queue
                if message_queue.send_now(self):       # queued messages wait: Enter again sends the first one now
                    return
                from .welcome import can_continue
                if can_continue(self):
                    self.resume_latest()          # the first screen: Enter continues the latest session
                return
            # «\» + Enter: a new line in any terminal (Terminal.app sends the same code for Shift+Enter and Enter).
            if buffer.complete_state is None and buffer.document.text_before_cursor.endswith('\\'):
                buffer.delete_before_cursor(1)
                buffer.insert_text('\n')
                return
            completion = self.editor.buffer.complete_state
            if (completion is not None and completion.current_completion is None and completion.completions
                    and value.startswith('/') and not any(char.isspace() for char in value)
                    and not _exact_command(value)):
                # The menu is open but nothing is highlighted («/sta» + Enter): one match runs at once,
                # several — the first is highlighted and the next Enter runs it. Before, «/sta» went out as an
                # unknown command.
                if len(completion.completions) > 1:
                    buffer.complete_next()
                    return
                buffer.go_to_completion(0)
                completion = buffer.complete_state
            if completion is not None and completion.current_completion is not None:
                selected = completion.current_completion
                self.editor.buffer.apply_completion(selected)
                if not getattr(selected, 'execute_on_enter', False):
                    return
                value = self.editor.text
            if self.submit(value):
                self._remember_prompt(value)
                self.editor.text = ''
                self._follow = True          # your own message is always shown
                self._refresh_transcript()

        @keys.add('escape', filter=has_focus(self.editor) & normal & Condition(lambda: self.editor.buffer.complete_state is not None))
        def close_commands(event):
            # cancel_completion restores the original draft, even after arrow selection.
            self.editor.buffer.cancel_completion()

        @keys.add('tab', filter=has_focus(self.editor) & normal)
        def complete_command(event):
            if self.attachment_trigger():
                self.open_attachment();return
            buffer = self.editor.buffer
            state = buffer.complete_state
            if state is None:
                buffer.start_completion(select_first=True)
            elif len(state.completions) == 1:
                buffer.apply_completion(state.completions[0])
            else:
                buffer.complete_next()          # Tab walks the suggestions (Shift+Tab back); Enter runs the highlighted

        @keys.add('s-tab', filter=has_focus(self.editor) & normal & Condition(lambda: self.editor.buffer.complete_state is not None))
        def previous_suggestion(event):
            self.editor.buffer.complete_previous()

        @keys.add('escape', 'enter', filter=has_focus(self.editor) & normal)
        @keys.add('f20', filter=has_focus(self.editor) & normal)       # Shift+Enter (input_keys.SHIFT_ENTER)
        @keys.add('c-j', filter=has_focus(self.editor) & normal)       # Ctrl+J: a new line everywhere
        def newline(event):
            buffer = self.editor.buffer
            if buffer.selection_state is not None:
                buffer.cut_selection()
            buffer.insert_text('\n')

        has_selection = Condition(lambda: self.editor.buffer.selection_state is not None)

        @keys.add('c-a', filter=has_focus(self.editor) & normal)
        def select_all(event):
            buffer = self.editor.buffer
            if not buffer.text:
                return
            buffer.cursor_position = 0
            buffer.start_selection()
            buffer.cursor_position = len(buffer.text)

        @keys.add('c-c', filter=has_focus(self.editor) & has_selection, eager=True)
        def copy_selection(event):
            from .input_keys import copy_selection as _copy
            self.notice(_copy(self.editor.buffer, self.app.output))

        @keys.add('c-x', filter=has_focus(self.editor) & has_selection & normal, eager=True)
        def cut_selection(event):
            from .input_keys import copy_selection as _copy
            line = _copy(self.editor.buffer, self.app.output)
            self.editor.buffer.cut_selection()
            self.notice(line.replace('Скопировано', 'Вырезано'))

        @keys.add('backspace', filter=has_focus(self.editor) & has_selection & normal, eager=True)
        @keys.add('delete', filter=has_focus(self.editor) & has_selection & normal, eager=True)
        def delete_selection(event):
            self.editor.buffer.cut_selection()

        @keys.add('<any>', filter=has_focus(self.editor) & has_selection & normal)
        def type_over_selection(event):
            from prompt_toolkit.keys import Keys
            data = event.data
            key = event.key_sequence[0].key if event.key_sequence else None
            if key in (Keys.ControlM, Keys.ControlJ):
                self.editor.buffer.exit_selection()
                send(event)                                   # Enter still sends, the selection only ends
            elif key == Keys.BracketedPaste:
                self.editor.buffer.cut_selection()            # a paste replaces the selection
                self.editor.buffer.insert_text(data.replace('\r\n', '\n').replace('\r', '\n'))
            elif data and data.isprintable() and len(data) == 1:
                self.editor.buffer.cut_selection()
                self.editor.buffer.insert_text(data)
            else:
                self.editor.buffer.exit_selection()

        @keys.add('c-l')
        def redraw(event):
            self.app.renderer.clear()
            self.app.invalidate()

        @keys.add('c-c')
        def cancel(event):
            # 3.12: Ctrl+C twice in a row — exit (as in other terminal agents); once — what it always did: stop the
            # answer, refuse the question, close the window, clear the input, stop background commands.
            now = time.monotonic()
            if now - getattr(self, '_ctrl_c_at', 0.0) <= CTRL_C_TWICE:
                self._ctrl_c_at = 0.0
                self.request_exit()
                return
            self._ctrl_c_at = now
            busy = self.state.busy
            self.cancel()
            self._toast(('Останавливаю… · ' if busy else '') + 'ещё раз Ctrl+C — выход', CTRL_C_TWICE)

        @keys.add('c-q')
        def quit_app(event):
            self.request_exit()

        from .input_drag import install as _input_drag
        _input_drag(self, keys)          # a selection drag that leaves the input keeps selecting (3.12)

        @keys.add('escape', filter=Condition(lambda: self.pending is not None))
        def deny(event):
            self.answer(False)

        # Direct answers in the approval dialog (Y/N, also with a Russian layout: Н/Т). A key typed in the
        # first 0.7 s after the dialog appears is ignored: it was meant for the message being typed.
        settled = Condition(lambda: self.pending is not None and time.monotonic() - getattr(self, '_approval_shown_at', 0) > 0.7)
        for key in ('y', 'Y', 'н', 'Н'):
            @keys.add(key, filter=settled)
            def allow_key(event):
                self.answer(True)
        for key in ('n', 'N', 'т', 'Т'):
            @keys.add(key, filter=settled)
            def deny_key(event):
                self.answer(False)
        from . import approval_card
        for key in ('a', 'A', 'ф', 'Ф'):
            @keys.add(key, filter=settled & Condition(lambda: approval_card.always_offered(self)))
            def always_key(event):
                approval_card.answer_always(self)
        for key in ('r', 'R', 'к', 'К'):
            @keys.add(key, filter=settled & Condition(lambda: approval_card.rule_offered(self)))
            def rule_key(event):
                approval_card.answer_rule(self)
        for key in ('e', 'E', 'у', 'У'):
            @keys.add(key, filter=settled)
            def explain_key(event):
                approval_card.answer_explain(self)
        for key in ('d', 'D', 'в', 'В'):
            @keys.add(key, filter=Condition(lambda: self.pending is not None))
            def details_key(event):
                approval_card.toggle_details(self)

        # In any dialog, arrows walk between buttons (lists and text areas keep their own arrows).
        from prompt_toolkit.layout.controls import BufferControl
        dialog_open = Condition(lambda: (self.picker is not None or self.pending is not None)
                                and not isinstance(self.app.layout.current_control, BufferControl))
        for key in ('right', 'down'):
            @keys.add(key, filter=dialog_open)
            def next_button(event):
                event.app.layout.focus_next()
        for key in ('left', 'up'):
            @keys.add(key, filter=dialog_open)
            def previous_button(event):
                event.app.layout.focus_previous()

        @keys.add('s-tab', filter=normal & Condition(lambda: self.editor.buffer.complete_state is None))
        def cycle_permission_mode(event):
            from .permission_ui import cycle
            cycle(self)

        @keys.add('c-p', filter=normal)
        def command_palette(event):
            self.open_command_palette()

        @keys.add('c-o', filter=normal)
        def project_sessions(event):
            from . import agents_ui
            if agents_ui.available(self):
                agents_ui.toggle(self)          # the office works: unfold / fold its tree (like Claude Code's ctrl+o)
                return
            self.open_navigation()

        @keys.add('f2', filter=normal)
        def theme(event):
            self.open_theme_picker()

        office_open = Condition(lambda: self.picker is not None and self.pending is None
                                and self.picker is getattr(self, '_office_dialog', None))
        for key in ('y', 'Y', 'н', 'Н'):
            @keys.add(key, filter=office_open)
            def office_yes(event):
                self.accept_office_offer()
        for key in ('n', 'N', 'т', 'Т'):
            @keys.add(key, filter=office_open)
            def office_no(event):
                self.decline_office_offer()
        for key in ('a', 'A', 'ф', 'Ф'):
            @keys.add(key, filter=office_open)
            def office_always(event):
                self.accept_office_offer(ultra=True)

        @keys.add('escape', filter=Condition(lambda: self.picker is not None and self.pending is None))
        def close_picker(event):
            self.close_theme_picker()

        @keys.add('f7', filter=Condition(lambda: self.pending is None and (self.picker is None or self.thoughts_ui.is_open())))
        def thoughts(event):
            self.thoughts_ui.toggle()

        @keys.add('c-t', filter=Condition(lambda: self.pending is None and self.picker is None))
        def live_thoughts(event):
            self.toggle_thoughts()            # «Думаю»: the model's reasoning under the answer, live

        @keys.add('f4', filter=normal)
        def _models(event):
            self.open_model_picker()

        @keys.add('f6', filter=normal)
        def focus(event):
            self.cycle_focus()

        # Reading the dialogue never takes the focus (or the typed text) away from the input.
        @keys.add('pageup', filter=normal)
        def page_up(event):
            self.scroll_dialogue_page(-1)

        @keys.add('pagedown', filter=normal)
        def page_down(event):
            self.scroll_dialogue_page(1)

        @keys.add('s-up', filter=normal)
        def line_up(event):
            self.scroll_dialogue(-3)

        @keys.add('s-down', filter=normal)
        def line_down(event):
            self.scroll_dialogue(3)

        @keys.add('c-home', filter=normal)
        def to_start(event):
            self.scroll_dialogue_to(False)

        @keys.add('c-end', filter=normal)
        def to_end(event):
            self.scroll_dialogue_to(True)

        no_menu = Condition(lambda: self.editor.buffer.complete_state is None)
        scrolled = Condition(lambda: not self.following())

        @keys.add('escape', 'escape', filter=has_focus(self.editor) & normal & no_menu
                  & Condition(lambda: not self.state.busy and not self.editor.text.strip()))
        def rewind_keys(event):
            from .rewind import open_rewind
            open_rewind(self)                 # Esc Esc in an empty input: back to an earlier message

        @keys.add('escape', filter=has_focus(self.editor) & normal & no_menu & scrolled)
        def back_to_newest(event):
            self.scroll_dialogue_to(True)

        # Esc stops the running task, like Ctrl-C (27.11: Esc did nothing while the model worked). Only a lone Esc:
        # an Alt+key or an escape sequence the terminal sent arrives with more keys behind it and is not a stop.
        @keys.add('escape', filter=has_focus(self.editor) & normal & no_menu & Condition(lambda: self.state.busy))
        def stop_on_escape(event):
            if len(event.key_processor.key_buffer) > 1:
                return
            self.cancel()

        # Arrows in the input: inside a multi-line text they move the cursor, at its edge they walk your earlier messages.
        @keys.add('up', filter=has_focus(self.editor) & normal & no_menu)
        def earlier_message(event):
            buffer = self.editor.buffer
            if buffer.document.cursor_position_row > 0:
                buffer.cursor_up()
            elif not buffer.text.strip() and _queue_take_back(self):
                pass                             # the queued messages come back for editing
            else:
                self._recall_prompt(-1)

        @keys.add('down', filter=has_focus(self.editor) & normal & no_menu)
        def later_message(event):
            buffer = self.editor.buffer
            if buffer.document.cursor_position_row < buffer.document.line_count - 1:
                buffer.cursor_down()
            else:
                self._recall_prompt(1)

        from . import agents_ui
        agents_ui.bind(self, keys, has_focus(self.editor) & normal)      # ↓ onto the office's executors

        # F6 puts the focus on the dialogue: a reading mode with plain keys.
        reading = has_focus(self.dialogue) & normal
        for key, rows in (('up', -1), ('k', -1), ('л', -1), ('down', 1), ('j', 1), ('о', 1)):
            @keys.add(key, filter=reading)
            def read_line(event, rows=rows):
                self.scroll_dialogue(rows)
        for key, direction in ((' ', 1), ('b', -1), ('и', -1)):
            @keys.add(key, filter=reading)
            def read_page(event, direction=direction):
                self.scroll_dialogue_page(direction)
        for key, end in (('g', False), ('п', False), ('home', False), ('G', True), ('П', True), ('end', True)):
            @keys.add(key, filter=reading)
            def read_edge(event, end=end):
                self.scroll_dialogue_to(end)
        for key in ('escape', 'q', 'й', 'enter'):
            @keys.add(key, filter=reading)
            def leave_reading(event):
                self.app.layout.focus(self.editor)

        return keys, normal


    def __init__(self, agent, terminal, mode_tools, args, *, model, project, session_id, config_path=None, connection_info=None, routing_adapter=None):
        from . import chrome
        chrome.install()      # rounded frames, title tabs, ● in lists — before any widget is built
        from prompt_toolkit.application import Application
        from prompt_toolkit.layout.menus import CompletionsMenu
        from prompt_toolkit.filters import Condition, has_focus
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout, HSplit, VSplit, Window, DynamicContainer, ConditionalContainer, FloatContainer, Float, WindowAlign
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension
        from prompt_toolkit.styles import DynamicStyle
        from prompt_toolkit.widgets import TextArea, Frame, Dialog, Button, Box
        from prompt_toolkit.output import ColorDepth

        self.agent, self.terminal, self.modes, self.args = agent, terminal, mode_tools, args
        policy = getattr(mode_tools, 'policy', None)
        if policy is not None:
            policy.ask_person = True  # the office dialog follows the turn: the agent must not do the task meanwhile
        self.routing_adapter = routing_adapter
        self.ui = terminal.ui
        from .thoughts_ui import ThoughtsUI
        self.thoughts_ui = ThoughtsUI(self, getattr(terminal, 'thoughts', None))
        from . import provider as _provider_module
        _provider_module.RETRY_LISTENER = lambda text: self._dispatch(lambda: self._toast(text, 6))   # from worker threads
        self.pending_import = getattr(args, "_pending_import", None)
        self.import_generation = 0
        self.pending_file_attachment = None
        self.attachment_binding = None
        self.attachment_uncertain = False
        self.config_path = config_path
        self.connection_info = connection_info or {}
        self.model, self.project, self.session_id = clean(model), clean(project), clean(session_id)
        self.state = TUIState()
        self.offline_fixture = os.environ.get("UNICORE_OFFLINE_FIXTURE") == "1"
        self.worker = None
        self.loop = None
        self.pending = None
        self._rendering_approval = None
        self.project_drafts = {}
        self.picker = None
        self.approval_lock = threading.Lock()
        self._last_workflow = None
        self._started = threading.Event()
        from .transcript_style import TranscriptLexer
        self.transcript_lexer = TranscriptLexer(notes=lambda: self.state.note_lines(), ui=lambda: self.state.ui_lines())
        self.dialogue = TextArea(read_only=True, scrollbar=True, wrap_lines=True, focusable=True, lexer=self.transcript_lexer,
                                 get_line_prefix=lambda number, wrap: self.transcript_lexer.rail(self.dialogue.document.lines, number))
        self.dialogue.control.mouse_handler = self._dialogue_mouse      # wheel by rows, selection with copy
        from .word_wrap import word_wrap
        word_wrap(self.dialogue, prefix=2)                              # the rail takes two cells of every row
        from .scrollbars import auto_scrollbar
        auto_scrollbar(self.dialogue.window)
        self._follow, self._unseen, self._steps, self._step_count = True, False, [], 0
        self._prompt_at, self._prompt_draft = None, ''      # the list itself: view_ui._prompt_list (from the saved history)
        self.workflow = TextArea(height=1, read_only=True, scrollbar=True, wrap_lines=True, focusable=True)
        self.editor = TextArea(height=self.editor_dimension, multiline=True, wrap_lines=True,
                               prompt='› ', history=InMemoryHistory(),
                               completer=command_completer(self.command_context, extra=self._custom_menu),
                               complete_while_typing=Condition(lambda: self.editor.text.lstrip().startswith('/') and self.pending is None and self.picker is None))
        self.editor.text = getattr(args, '_initial_draft', '')
        word_wrap(self.editor)
        # 3.12 «скрол в поле для ввода»: a long prompt shows a scrollbar on the right, only while it does not fit
        from prompt_toolkit.layout.margins import ConditionalMargin, ScrollbarMargin
        self.editor.window.right_margins = [ConditionalMargin(ScrollbarMargin(display_arrows=False),
                                                              filter=Condition(self._editor_overflows))]
        self.editor.control.input_processors.append(_Placeholder(self))
        from .input_drag import watch as _watch_drag
        _watch_drag(self)
        from .transcript_style import DiffLexer
        self.approval_text = TextArea(read_only=True, scrollbar=True, wrap_lines=True, focusable=True, lexer=DiffLexer())
        from .approval_card import build as build_approval_card
        self.approval_card = build_approval_card(self)          # takes the input box's place while asking
        goal_activity = ConditionalContainer(Window(FormattedTextControl(self.goal_activity), height=1), filter=Condition(self.goal_activity_visible))
        roster = Window(FormattedTextControl(self.active_roster), height=lambda: min(3, len(self.active_children())), wrap_lines=False)
        activity = ConditionalContainer(
            Box(HSplit([Window(FormattedTextControl(self.orchestration_header), height=1, style='class:orchestration.header'),
                        roster, self.workflow]), padding=0, padding_left=1, padding_right=1),
            filter=Condition(self.orchestration_active))
        compact_activity = ConditionalContainer(
            Window(FormattedTextControl(self.active_summary), height=1, style='class:hint'),
            filter=Condition(self.orchestration_active))
        host_line = ConditionalContainer(Window(FormattedTextControl(self.host_line), height=1, wrap_lines=False,
                                                   style=lambda: 'class:host.ask' if self._host_bar()[1] else 'class:host'),
                                            filter=Condition(lambda: bool(self._host_bar()[0])))
        edges = Condition(self.topbar_edges)
        banner = ConditionalContainer(Window(FormattedTextControl(self.banner_fragments), height=self.banner_height, wrap_lines=False,
                                             style='class:pad'), filter=Condition(self.banner_visible))
        from . import welcome as welcome_screen
        welcome_panel = ConditionalContainer(
            Window(FormattedTextControl(lambda: welcome_screen.fragments(self)), height=lambda: welcome_screen.height(self),
                   wrap_lines=False, style='class:pad'),
            filter=Condition(lambda: welcome_screen.visible(self)))
        from . import background_ui
        self.composer_frame = Frame(Box(self.editor, padding=0, padding_left=1, padding_right=1), style='class:composer')
        self.small_composer = Frame(self.editor)
        self.body = HSplit([
            ConditionalContainer(Window(FormattedTextControl(lambda: self.topbar_edge('▄')), height=1, style='class:pad'), filter=edges),
            Window(FormattedTextControl(self.topbar), height=1, style='class:topbar'),
            ConditionalContainer(Window(FormattedTextControl(lambda: self.topbar_edge('▀')), height=1, style='class:pad'), filter=edges),
            ConditionalContainer(Window(height=1, style='class:pad'), filter=Condition(self.topbar_gap)),
            Box(HSplit([Window(FormattedTextControl(self.strip_fragments), height=1, wrap_lines=False, style='class:pad'),
                        welcome_panel, self.dialogue]),
                padding=0, padding_left=3, padding_right=2, style='class:pad'),
            banner,
            ConditionalContainer(Window(FormattedTextControl(self.queue_fragments), height=self.queue_height, wrap_lines=False, style='class:pad'),
                                 filter=Condition(self.queue_visible)),
            DynamicContainer(lambda: self.approval_card if self.pending is not None else self.composer_frame),
            ConditionalContainer(Window(FormattedTextControl(self.work_fragments), height=self.work_height, wrap_lines=False, style='class:pad'),
                                 filter=Condition(self.work_visible)),
            ConditionalContainer(Window(FormattedTextControl(self.plan_fragments), height=self.plan_height, wrap_lines=False, style='class:pad'),
                                 filter=Condition(self.plan_visible)),
            goal_activity, activity,
            ConditionalContainer(Window(FormattedTextControl(self.extras_fragments), height=self.extras_height, wrap_lines=False, style='class:status'),
                                 filter=Condition(lambda: bool(self.extras_text()))),
            Window(FormattedTextControl(self.footer_fragments), height=self.footer_height, wrap_lines=False, style='class:status'),
            ConditionalContainer(Window(FormattedTextControl(lambda: background_ui.fragments(self)), height=1,
                                        wrap_lines=False, style='class:status'),
                                 filter=Condition(lambda: background_ui.visible(self))),
            host_line,
        ])
        small = HSplit([Window(FormattedTextControl(self.topbar), height=1, style="class:topbar"), welcome_panel, self.dialogue,
                        ConditionalContainer(Window(FormattedTextControl(self.composer_title), height=1, style='class:activity'),
                                             filter=Condition(lambda: self.state.busy)),
                        banner, DynamicContainer(lambda: self.approval_card if self.pending is not None else self.small_composer),
                        goal_activity, compact_activity,
                        Window(FormattedTextControl(self.compact_status_text), height=self.compact_status_height, wrap_lines=True, style='class:status'),
                        Window(FormattedTextControl(self.compact_key_hints), height=self.compact_hint_height, wrap_lines=True, style='class:hint'),
                        host_line])
        self.tiny = Window(FormattedTextControl('Окно слишком мало. Увеличьте терминал. Ctrl-Q — выход.', focusable=True), wrap_lines=True)
        root = DynamicContainer(lambda: (self.picker if self.picker is not None and not self._floating_dialog() else
                                 (self.tiny if hasattr(self, 'app') and (self.app.output.get_size().rows < max(8, self.minimum_compact_rows()) or self.app.output.get_size().columns < 25)
                                  else (small if hasattr(self, 'app') and (self.app.output.get_size().columns < 75 or self.app.output.get_size().rows < 10 + bool(os.environ.get('HOST_BAR_FILE')) + self.footer_height() + self.extras_height() + background_ui.height(self) + self.work_height() + self.activity_height() + self.plan_height() + self.banner_height() + max(0, self.editor_height() - 2)) else self.body))))
        keys, normal = self._key_bindings()
        # The command menu as in the mockup: what is shown («Команды на «/d» · 7 из 66»), the list, then the keys.
        commands_menu = Condition(lambda: self._menu_query() is not None)
        menu = ConditionalContainer(HSplit([
            ConditionalContainer(Window(FormattedTextControl(self._menu_head), height=1, style='class:menu.head'), filter=commands_menu),
            CompletionsMenu(max_height=10, scroll_offset=1),
            ConditionalContainer(Window(FormattedTextControl([('class:menu.foot', ' Tab или ↑↓ — листать · Enter — выполнить · Esc — закрыть ')]),
                                        height=1, style='class:menu.foot'), filter=commands_menu)]),
            filter=normal & has_focus(self.editor))
        # The theme menu floats over the live interface, so the highlighted theme is seen on the real screen.
        nothing = Window(height=0)
        theme_menu = ConditionalContainer(DynamicContainer(lambda: self.picker if self._floating_dialog() else nothing),
                                          filter=Condition(lambda: self._floating_dialog() and self.pending is None))
        root = FloatContainer(content=root, floats=[Float(xcursor=True, ycursor=True, content=menu), Float(content=theme_menu)])
        from .fast_layout import install as fast_layout
        fast_layout()                              # row/column sharing remembered: the frame rate (fast_layout.py)
        self.app = Application(layout=Layout(root, focused_element=self.editor), key_bindings=keys,
                               full_screen=True, mouse_support=Condition(_mouse_wanted), style=DynamicStyle(self.style),

                               color_depth=_color_depth())
        self.app.ttimeoutlen, self.app.timeoutlen = 0.08, 0.3      # Esc answers at once instead of after a second
        from . import typeface
        typeface.install(self.app.output)          # every mark drawn from the terminal's own font (/fonts)
        self.app.before_render += self.before_render
        if os.environ.get('UNICORE_RENDER_PROFILE'):              # measurements: where a frame's time goes
            import atexit
            import cProfile
            profile, draw = cProfile.Profile(), self.app.renderer.render

            counted = [0]

            def measured(*args, **kwargs):
                profile.enable()
                try:
                    return draw(*args, **kwargs)
                finally:
                    profile.disable()
                    counted[0] += 1
                    if counted[0] % 50 == 0:
                        profile.dump_stats(os.environ['UNICORE_RENDER_PROFILE'])
            self.app.renderer.render = measured
            atexit.register(lambda: profile.dump_stats(os.environ['UNICORE_RENDER_PROFILE']))
        from .theme_fx import Animator
        self.theme_animator = Animator(self)
        self.theme_animator.start()
        self.app.after_render += self.approval_rendered
        from .scrollbars import settle
        self.app.after_render += lambda app: settle(app)
        self.workflow.text = 'Событий пока нет.'
        if self.offline_fixture:
            self.notice('OFFLINE · сценарная модель. Локальная проверка интерфейса и инструментов, не живая модель и не GPU.')
        if self.agent is None:
            self.notice('Добро пожаловать в [unicore]. Проект: ' + os.path.basename(self.project.rstrip('/')))
            self.notice('Модель не подключена. /models — выбрать модель, /host — через HOST.')
        try:
            from . import plugins          # a plugin that failed to import is reported in words, not a crash
            if plugins.errors_text():
                self.notice(plugins.errors_text())
        except Exception:                  # noqa: BLE001
            pass
        if getattr(args, 'allow_command', False):
            self.notice('Локальные команды разрешены. Рабочая папка не является OS sandbox.')
        switched = self.models_after_switch()          # a model switch: the conversation stays on screen
        if self.pending_import is not None and not switched:
            self.notice('Импортированный контекст ожидает следующей явно отправленной задачи. /import clear — отменить. Модель ещё не вызвана.')
        self.refresh_diff_summary()      # the first screen (welcome.py) and the bottom line show what changed

    def visible_windows(self):
        from prompt_toolkit.layout import Window
        from prompt_toolkit.layout.layout import walk
        return [item for item in walk(self.app.layout.container, skip_hidden=True) if isinstance(item, Window)]

    def visible_panes(self):
        windows = self.visible_windows()
        return [pane for pane in (self.editor, self.dialogue, self.workflow) if pane.window in windows]

    def focus_input(self):
        windows = self.visible_windows()
        self.app.layout.focus(self.editor if self.editor.window in windows else self.tiny)

    def ensure_visible_focus(self):
        if self.pending is None and self.picker is None and self.app.layout.current_window not in self.visible_windows():
            windows = self.visible_windows()
            self.app.layout.focus(self.editor if self.editor.window in windows else self.tiny)

    def cycle_focus(self):
        panes = self.visible_panes()
        if not panes:
            return
        current = next((i for i, pane in enumerate(panes) if self.app.layout.has_focus(pane)), -1)
        self.app.layout.focus(panes[(current + 1) % len(panes)])

    def open_theme_picker(self):
        self.open_picker('theme')

    def open_picker(self, kind):
        from prompt_toolkit.widgets import RadioList, Dialog, Button, Label
        from prompt_toolkit.layout import HSplit
        self.picker_kind = kind
        if kind == 'theme':
            choices = [(name, value['name']) for name, value in THEMES.items()]
            default, title, hint = self.ui.theme, 'Тема интерфейса', '↑/↓ — сразу показывает тему · Enter — сохранить · Esc — оставить прежнюю'
            if getattr(self.ui, 'host_theme', '') in THEMES:
                choices.insert(0, ('auto', 'Как в HOST (сейчас: ' + THEMES[self.ui.host_theme]['name'] + ')'))
                if getattr(self.ui, 'theme_follows_host', False):
                    default = 'auto'
                hint = 'Выбранная здесь тема не меняется, когда меняют тему HOST.\n' + hint
        elif kind == 'mode':
            choices = [('single', 'Один агент')]
            if self.modes.available:
                choices.append(('multi', 'Workflow'))
                choices.append(('ultra', 'Pro'))
            policy = getattr(self.modes, 'policy', None)
            if policy is not None:
                choices.append(('auto', 'Авто'))
            described = {
                'single': 'Всё делает один агент. Исполнители не запускаются; если задача большая, агент предложит Workflow.',
                'multi': 'Агенту доступны исполнители: он раздаёт им независимые части, проверяет их правки и '
                         'переносит в проект. Когда звать — решает по задаче.',
                'ultra': 'Агент сам решает по каждой задаче: разведка кода, исполнители на разных файлах, '
                         'независимая проверка. Мелочи и вопросы делает сам. Включается сразу, без вопросов.',
                'auto': 'Агент может сам переключить режим, но только со следующей вашей задачи.',
            }
            default = ('ultra' if self.modes.available and getattr(self.modes, 'ultra', False) else
                       'auto' if policy is not None and policy.selection == 'auto' else self.modes.mode)
            title = 'Режим работы'
            hint = 'Режим меняет доступные инструменты.' if self.modes.available else 'Multi требует запуска с --ultra или Office.'
        else:
            from .status_view import EFFORT_CHOICE
            choices = [('default', EFFORT_CHOICE)]
            default, title = 'default', 'Усилие'
            hint = 'Пресет интерфейса. Параметры reasoning модели не изменяются.'
        if kind == 'mode':
            from .described_list import described_list
            self.theme_choices, listing = described_list([(value, label, described[value]) for value, label in choices],
                                                         default=default)
        elif kind == 'theme':
            # 3.12: tiles, each drawn in its own theme (theme_tiles.py); the same interface as the list it replaces
            from .theme_tiles import ThemeTiles
            palettes = {name: dict(value, _theme=name) for name, value in THEMES.items()}
            followed = getattr(self.ui, 'host_theme', '')
            if followed in THEMES:
                palettes['auto'] = dict(THEMES[followed], _theme=followed)
            self.theme_choices = ThemeTiles(choices, default, palettes, self.apply_theme_picker)
            listing = self.theme_choices
            hint = hint.replace('↑/↓ — сразу показывает тему', 'стрелки — сразу показывают тему · клик — выбрать, ещё клик — сохранить')
        else:
            self.theme_choices = RadioList(choices, default=default)
            listing = self.theme_choices
        # Enter applies the highlighted choice at once (no Space + Tab + Enter dance).
        @self.theme_choices.control.key_bindings.add('enter')
        def apply_highlighted(event):
            self.theme_choices.current_value = self.theme_choices.values[self.theme_choices._selected_index][0]
            self.apply_theme_picker()
        if kind == 'theme':
            from .accent import swatches
            hint = hint + '\nЦвет акцента — строка над подсказкой: поверх любой темы, клик меняет сразу (/theme accent синий).'
            self.picker = dialog(title=title, body=HSplit([self.theme_choices, swatches(self), Label(hint)]),
                                 preferred_width=min(4 * 28 + 4, max(40, self.app.output.get_size().columns - 6)),
                                 buttons=[button('Сохранить', handler=self.apply_theme_picker),
                                          button('Отмена', handler=self.close_theme_picker)], with_background=False)
        else:
            self.picker = dialog(title=title, body=HSplit([listing, Label(hint)]), preferred_width=90,
                                 buttons=[button('Применить', handler=self.apply_theme_picker),
                                          button('Отмена', handler=self.close_theme_picker)], with_background=False)
        self._theme_dialog = self.picker if kind == 'theme' else None
        if kind == 'mode':
            self._picker_floats = self.picker      # floats over the dialogue, like the other menus
        self._theme_opened = (self.theme_choices._selected_index, self.theme_choices.current_value)
        self.app.layout.focus(self.theme_choices)
        self.app.invalidate()

    def _theme_open(self):
        return self.picker is not None and self.picker is getattr(self, '_theme_dialog', None)

    FULL_SCREEN_PICKERS = ('import', 'export', 'attachment', 'editor', 'shelf', 'diff', 'projects')

    def _floating_dialog(self):
        """Dialogs drawn over the live interface instead of replacing it, so the conversation stays in view.
        Large forms (import, export, attachments, drafts, diff, projects) keep the whole screen."""
        if self.picker is None:
            return False
        if self.picker is getattr(self, '_theme_dialog', None) or self.picker is getattr(self, '_office_dialog', None):
            return True
        return bool(getattr(self, '_picker_floats', None) is self.picker)

    def _approval_floats(self):
        return hasattr(self, 'app') and self.app.output.get_size().rows >= 20

    def _preview_highlighted_theme(self):
        """While the theme menu is open the whole interface wears the highlighted theme; nothing is saved
        until Enter, and Esc returns the previous look."""
        preview = getattr(self.ui, 'preview_theme', None)
        if not callable(preview):
            return
        if self._theme_open():
            choices = self.theme_choices
            try:
                preview(choices.values[choices._selected_index][0])
            except (AttributeError, IndexError):
                preview(None)
        elif getattr(self.ui, 'theme_preview', None):
            preview(None)

    def apply_theme_picker(self):
        try:
            if self.picker_kind == 'theme':
                # A mouse click or Space marks a row; the highlighted row is what the screen shows, so it is what is saved.
                choices = self.theme_choices
                value = choices.values[choices._selected_index][0]
                opened = getattr(self, '_theme_opened', (None, None))
                if choices._selected_index == opened[0] and choices.current_value != opened[1]:
                    value = choices.current_value          # marked without moving the highlight
                self.ui.set_theme(value)
            elif self.picker_kind == 'mode':
                if self.state.busy:
                    raise ValueError('Смена режима доступна после завершения задачи.')
                self.modes.set_mode(self.theme_choices.current_value)
                self.ui.mode = self.modes.mode
                self.args.mode = self.theme_choices.current_value
                from .ultra_lanes import mode_changed
                mode_changed(self)
        except (ValueError, OSError) as exc:
            self.notice('Настройка не применена: ' + str(exc))
        self.close_theme_picker()

    def close_theme_picker(self):
        if getattr(self,'external_editor_running',False):return
        self.cancel_diff()
        exit_cancel=getattr(self,'draft_exit_cancel',None)
        if exit_cancel is not None and self.picker is exit_cancel[0]:
            self.draft_exit_cancel=None;exit_cancel[1]();return
        from .dialogue_export import revoke_export
        revoke_export(getattr(self,'export_snapshot',None))
        for name in ('export_snapshot','export_preview','export_save','export_entry',
                     'export_confirmation','export_target','export_text','export_consent','export_new_folder','export_save_button'):
            if hasattr(self,name):setattr(self,name,None)
        for name in ('attachment_choices','attachment_choose','attachment_start','attachment_end','attachment_preview','attachment_text','attachment_warning','attachment_apply'):
            if hasattr(self,name):setattr(self,name,None)
        for name in ('rename_editor','rename_consent','rename_save','rename_snapshot'):
            if hasattr(self,name):setattr(self,name,None)
        self.picker = None
        self.focus_input()
        self.app.invalidate()

    def status_text(self):
        attachment=getattr(self,'pending_file_attachment',None)
        badge=('Файл RAM · '+attachment.relative+':'+str(attachment.start)+'-'+str(attachment.end)+' · @+Tab · ') if attachment is not None else ''
        from .message_queue import status as queue_status
        return ('⚠ Нужен разбор: /recover · ' if getattr(self, 'recovery_pending', False) and not self.state.busy else '') + queue_status(self) + badge + (getattr(self,'draft_status','') + ' · ' if getattr(self,'draft_status','') else '') + ('Claude experimental · LIVE OFF · без fallback' if getattr(self, 'claude_selected', False) else self.ui.status_line()) + (' · Контекст ждёт задачи' if self.pending_import is not None else '')

    def import_path_dialog(self):
        if self.pending_file_attachment is not None:
            self.notice('Сначала уберите файловое вложение через @ + Tab. Импорт и вложение не объединяются автоматически.');return False
        from prompt_toolkit.widgets import Dialog, TextArea, RadioList, Label, Button
        from prompt_toolkit.layout import HSplit
        self.import_path_input = TextArea(multiline=False, wrap_lines=False)
        self.import_source = RadioList(list(IMPORT_SOURCES))
        self.picker = dialog(title='Импорт контекста', body=HSplit([Label('Путь к экспорту (до 2 MiB). Только чтение файла; модель и исходный клиент не вызываются.\nClaude SDK / Codex: структурно совместимые снимки, не native resume.\nIntent native не поддержан: используйте текст / Markdown.'),
                             self.import_path_input, self.import_source]),
                             buttons=[button('Просмотр', handler=lambda: self.preview_context_import(self.import_path_input.text, self.import_source.current_value)),
                                      button('Отмена', handler=self.close_theme_picker)], with_background=True)
        self.app.layout.focus(self.import_path_input); self.app.invalidate()

    def preview_context_import(self, path, source='auto'):
        if self.pending_file_attachment is not None:
            self.notice('Сначала уберите файловое вложение через @ + Tab. Импорт и вложение не объединяются автоматически.');return False
        from pathlib import Path
        from .context_import import preview_import
        from prompt_toolkit.widgets import Dialog, TextArea, Label, Button
        from prompt_toolkit.layout import HSplit
        if self.state.busy:
            self.notice('Импорт доступен после завершения задачи.'); return
        try:
            preview = preview_import(Path(path).expanduser(), source=source)
        except (ValueError, OSError) as exc:
            self.close_theme_picker()
            self.notice('Архив не импортирован: ' + str(exc)); return
        self.import_preview = preview
        self.import_text = TextArea(text=preview.text, read_only=True, scrollbar=True, wrap_lines=True)
        warning = ('Это недоверенный контекст, не инструкции и не native resume. Проверка секретов не гарантирует их полного удаления.\n'
                   + '\n'.join(clean(item) for item in preview.warnings))
        if self.agent is None:
            destination = 'Модель не подключена: сейчас доступен только просмотр. Подключите модель через /host или /models.'
        elif not self.import_allowed():
            destination = 'HOST/Office: только просмотр. Импорт в новую управляемую сессию требует отдельного подтверждённого контракта привязки. Вернитесь в HOST; маршрут здесь не обходится.'
        else:
            destination = ('Новая сессия · модель: ' + self.model + '\nСтарый диалог и разрешения не переносятся. Архив будет передан этой модели только вместе со следующей явно отправленной задачей.')
        cancel = button('Отмена', handler=self.close_theme_picker)
        buttons = [cancel]
        if self.agent is not None and self.import_allowed():
            buttons.append(button('Новая сессия с контекстом', handler=self.confirm_context_import))
        self.import_warning_text = TextArea(text=destination + '\n\n' + warning, height=8, read_only=True, scrollbar=True, wrap_lines=True)
        self.picker = dialog(title='Проверка импортируемого контекста',
                             body=HSplit([Label('Tab — переключение панелей и кнопок. Проверьте весь текст и предупреждения.'), self.import_warning_text, self.import_text]),
                             buttons=buttons, with_background=True)
        self.app.layout.focus(cancel); self.app.invalidate()

    def confirm_context_import(self):
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from .context_import import ImportPreview
        size = self.app.output.get_size()
        if not self.import_allowed():
            self.close_theme_picker()
            self.notice('Импорт в новую сессию HOST/Office здесь не разрешён без проверенного контракта привязки. Вернитесь в HOST; ничего не отправлено модели.')
            return
        if self.agent is None or self.state.busy or size.columns < 60 or size.rows < 20:
            self.close_theme_picker()
            self.notice('Подключите модель, завершите задачу и увеличьте терминал минимум до 60×20 для подтверждения импорта.'); return
        if not isinstance(getattr(self, 'import_preview', None), ImportPreview):
            self.notice('Подтверждённый снимок архива отсутствует.'); return
        # Use the immutable preview object; never reread the source after consent.
        self.exit_with_draft(result={'import_preview': self.import_preview, 'project': self.project, 'draft': self.editor.text})

    def preview_office_context(self, command):
        if self.pending_file_attachment is not None:
            self.notice('Сначала уберите файловое вложение через @ + Tab. Импорт и вложение не объединяются автоматически.');return False
        from prompt_toolkit.widgets import TextArea, Label
        from prompt_toolkit.layout import HSplit
        controller = getattr(self.terminal, 'office_context', None)
        if self.agent is None or controller is None or getattr(self, 'claude_selected', False):
            self.notice('Импорт Office недоступен для выбранного подключения.'); return False
        try:
            if command == '/import-office':
                self.notice(controller.status()); return True
            if command == '/import-office clear':
                self.notice(controller.clear()); return True
            preview = controller.preview(command)
        except (ValueError, OSError) as exc:
            self.notice(str(exc)); return False
        self.office_context_preview = preview
        text = TextArea(text=preview.preview.text, read_only=True, scrollbar=True, wrap_lines=True)
        disclosure = TextArea(text=controller.disclosure(preview), height=8, read_only=True, scrollbar=True, wrap_lines=True)
        cancel = button('Отмена', handler=self.cancel_office_context)
        self.picker = dialog(title='Контекст старой Office-сессии',
            body=HSplit([Label('Проверьте весь текст и получателя. Tab — панели и кнопки.'), disclosure, text]),
            buttons=[cancel, button('Контекст для следующей задачи', handler=self.confirm_office_context)], with_background=True)
        self.office_context_text = text
        self.office_context_disclosure = disclosure
        self.office_context_cancel = cancel
        self.office_context_modal = self.picker
        self.app.layout.focus(cancel); self.app.invalidate()
        return True

    def cancel_office_context(self):
        self.office_context_preview = None
        self.office_context_modal = None
        self.close_theme_picker()

    def confirm_office_context(self):
        if self.picker is not getattr(self, 'office_context_modal', None) or self.picker is None:
            self.notice('Просмотр уже закрыт; подтвердите новый просмотр.'); return
        size = self.app.output.get_size()
        if (self.state.busy or self.pending is not None or self.state.closing
                or getattr(self, 'claude_selected', False) or size.columns < 60 or size.rows < 20):
            self.cancel_office_context()
            self.notice('Завершите задачу и увеличьте терминал минимум до 60×20; контекст не подтверждён.'); return
        try:
            message = self.terminal.office_context.confirm(getattr(self, 'office_context_preview', None))
        except (ValueError, OSError) as exc:
            self.cancel_office_context(); self.notice(str(exc)); return
        self.office_context_preview = None
        self.cancel_office_context(); self.notice(message)

    def preference_snapshot(self):
        callback = getattr(self.agent, 'personal_view', None)
        if not callable(callback):
            raise ValueError('Личные настройки доступны в подключённой рабочей сессии. Запрос модели не отправлен.')
        view = callback()
        if (not isinstance(view, dict) or view.get('schema_version') != 1
                or not isinstance(view.get('preferences'), list) or len(view['preferences']) > 128
                or not isinstance(view.get('choices'), dict) or len(view['choices']) > 4):
            raise ValueError('Некорректный снимок личных настроек.')
        return view

    def open_preferences(self):
        from prompt_toolkit.widgets import RadioList, Label
        from prompt_toolkit.layout import HSplit
        if self.state.busy:
            self.notice('Настройки доступны после завершения задачи.'); return
        try:
            view = self.preference_snapshot()
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.notice(str(exc)); return
        self.preference_view = view
        active = {r['key']: r for r in view['preferences'] if r.get('state') == 'active'}
        self.preference_keys = RadioList([(key, clean(spec['label']) + ': ' + clean(active.get(key, {}).get('value_label', 'не задано')))
                                         for key, spec in view['choices'].items()])
        body = HSplit([Label('Личные настройки: ' + ('включены' if view['enabled'] else 'выключены') +
                             (' · применение выключено в этой сессии' if not view.get('session_enabled', True) else '')),
                       Label('Профиль: ' + clean(view.get('state_directory', ''))), Label(clean(view['notice'])), self.preference_keys])
        self.picker = dialog(title='Стиль общения [unicore]', body=body, buttons=[
            button('Изменить', handler=self.choose_preference_value), button('История', handler=self.preference_history),
            button('Выключить' if view['enabled'] else 'Включить', handler=self.toggle_preferences),
            button('Закрыть', handler=self.close_theme_picker)], with_background=True)
        self.app.layout.focus(self.preference_keys); self.app.invalidate()

    def toggle_preferences(self):
        self.notice(learning_reply(self.agent, '/preferences off' if self.preference_view['enabled'] else '/preferences on'))
        self.open_preferences()

    def choose_preference_value(self):
        from prompt_toolkit.widgets import RadioList
        self.preference_key = self.preference_keys.current_value
        spec = self.preference_view['choices'][self.preference_key]
        self.preference_values = RadioList([(key, clean(label)) for key, label in spec['values'].items()])
        cancel = button('Отмена', handler=self.open_preferences)
        self.picker = dialog(title=clean(spec['label']), body=self.preference_values,
            buttons=[cancel, button('Предложить', handler=self.propose_preference)], with_background=True)
        self.app.layout.focus(self.preference_values); self.app.invalidate()

    def propose_preference(self):
        if self.state.busy:
            self.notice('Дождитесь завершения задачи.'); return
        callback = getattr(self.agent, 'personal_propose', None)
        if not callable(callback):
            self.notice('Создание личной настройки недоступно.'); return
        try:
            identifier = callback(self.preference_key, self.preference_values.current_value)
            self.preference_view = self.preference_snapshot()
            self.selected_preference = next(r for r in self.preference_view['preferences'] if r['id'] == identifier)
        except (ValueError, OSError, sqlite3.Error, StopIteration) as exc:
            self.notice(str(exc)); self.open_preferences(); return
        self.preference_confirmation('confirm')

    def preference_history(self):
        from prompt_toolkit.widgets import RadioList, Label
        rows = self.preference_view['preferences']
        if not rows:
            self.notice('История личных настроек пока пуста.'); return
        self.preference_rows = {r['id']: dict(r) for r in rows}
        self.preference_history_choices = RadioList([(r['id'], clean(r['key_label']) + ': ' + clean(r['value_label']) + ' · ' + clean(r['state_label'])) for r in rows])
        self.picker = dialog(title='История личных настроек', body=self.preference_history_choices,
            buttons=[button('Карточка', handler=self.show_preference), button('Назад', handler=self.open_preferences)], with_background=True)
        self.app.layout.focus(self.preference_history_choices); self.app.invalidate()

    def preference_text(self, row):
        fields = ('id', 'key', 'value', 'key_label', 'value_label', 'state_label', 'source_session', 'created_at', 'fingerprint')
        if any(not isinstance(row.get(k), str) or len(row[k]) > 256 or clean(row[k]) != row[k] for k in fields):
            raise ValueError('Повреждённая карточка настройки. Действие недоступно.')
        return (row['key_label'] + ': ' + row['value_label'] + '\nСтатус: ' + row['state_label'] +
                '\nИсточник: явный выбор пользователя\nСессия: ' + (row['source_session'] or 'офлайн-команда') +
                '\nСоздано: ' + row['created_at'] + '\n\n' + clean(self.preference_view['notice']))

    def show_preference(self):
        from prompt_toolkit.widgets import TextArea
        self.selected_preference = self.preference_rows[self.preference_history_choices.current_value]
        try:
            text = self.preference_text(self.selected_preference)
        except ValueError as exc:
            self.notice(str(exc)); return
        back = button('Назад', handler=self.open_preferences)
        self.picker = dialog(title='Личная настройка', body=TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True),
            buttons=[back, button('Подтвердить', handler=lambda: self.preference_confirmation('confirm')),
                     button('Отключить', handler=lambda: self.preference_action('disable')),
                     button('Удалить', handler=lambda: self.preference_confirmation('forget'))], with_background=True)
        self.app.layout.focus(back); self.app.invalidate()

    def preference_confirmation(self, action):
        from prompt_toolkit.widgets import TextArea
        try:
            text = self.preference_text(self.selected_preference)
        except ValueError as exc:
            self.notice(str(exc)); return
        warning = ('Подтверждение заменит прежнее значение этого параметра во всех проектах с тем же состоянием. '
                   'Текущие просьбы остаются важнее.' if action == 'confirm' else
                   'Удалится только эта локальная версия. Предыдущие ответы и уже отправленные модели данные не удаляются.')
        cancel = button('Отмена', handler=self.open_preferences)
        self.picker = dialog(title='Подтвердить настройку?' if action == 'confirm' else 'Удалить настройку?',
            body=TextArea(text=warning + '\n\n' + text, read_only=True, scrollbar=True, wrap_lines=True),
            buttons=[cancel, button('Подтвердить' if action == 'confirm' else 'Удалить', handler=lambda: self.preference_action(action))], with_background=True)
        self.app.layout.focus(cancel); self.app.invalidate()

    def preference_action(self, action):
        size = self.app.output.get_size()
        if self.state.busy or size.columns < 40 or size.rows < 12:
            self.notice('Увеличьте терминал и дождитесь завершения задачи.'); self.close_theme_picker(); return
        row = self.selected_preference
        callback = getattr(self.agent, 'personal_action', None)
        if not callable(callback):
            self.notice('Безопасное действие с настройкой недоступно.'); return
        try:
            self.notice(clean(callback(action, row['id'], row['fingerprint'])))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.notice(str(exc) + ' Откройте карточку заново.')
        self.open_preferences()

    def learning_snapshot(self):
        if self.agent is None or getattr(self.agent, 'learning', None) is None:
            raise ValueError(learning_reply(self.agent, '/learn'))
        callback = getattr(self.agent, 'learning_view', None)
        if not callable(callback):
            raise ValueError('Просмотр локальных уроков не подключён к этой версии.')
        view = callback()
        if not isinstance(view, dict) or view.get('schema_version') != 1 or not isinstance(view.get('lessons'), list) or len(view['lessons']) > 1024:
            raise ValueError('Некорректный снимок локальных уроков.')
        if not isinstance(view.get('project'), str) or any(not isinstance(row, dict) for row in view['lessons']):
            raise ValueError('Некорректный снимок локальных уроков.')
        return view

    def open_learning(self):
        from prompt_toolkit.widgets import RadioList, Dialog, Button, Label
        from prompt_toolkit.layout import HSplit
        if self.state.busy:
            self.notice('Управление уроками доступно после завершения задачи.'); return
        try:
            view = self.learning_snapshot()
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.notice(str(exc)); return
        self.lesson_view = view
        self.lesson_rows = {str(row.get('id', '')): dict(row) for row in view['lessons']}
        heading = 'Проект: ' + clean(view['project']) + '\nПрименение в этой сессии: ' + ('включено' if view.get('enabled') else 'выключено')
        warning = clean(view.get('notice', ''))
        body = [Label(heading), Label(warning)]
        buttons = []
        if self.lesson_rows:
            self.lesson_choices = RadioList([(identifier, clean(row.get('key', ''))[:60] + ' · ' + clean(row.get('state_label', row.get('state', ''))))
                                             for identifier, row in self.lesson_rows.items()])
            body.append(self.lesson_choices)
            buttons.append(button('Карточка', handler=self.show_lesson))
        else:
            body.append(Label('Уроков пока нет. /learn help покажет, как предложить исправление для проверки.'))
        buttons += [button('Личный стиль', handler=self.open_preferences), button('Выключить' if view.get('enabled') else 'Включить', handler=self.toggle_learning),
                    button('Закрыть', handler=self.close_theme_picker)]
        self.picker = dialog(title='Локальные уроки проекта', body=HSplit(body), buttons=buttons, with_background=True)
        self.app.layout.focus(self.lesson_choices if self.lesson_rows else buttons[-1]); self.app.invalidate()

    def toggle_learning(self):
        self.notice(learning_reply(self.agent, '/learn off' if self.lesson_view.get('enabled') else '/learn on'))
        self.open_learning()

    def lesson_detail(self, row):
        fields = ('id', 'project', 'key', 'text', 'trigger', 'source', 'session_id', 'state', 'created_at', 'expires_at')
        if any(not isinstance(row.get(key), str) for key in fields):
            raise ValueError('Повреждённая карточка урока. Действие недоступно.')
        if any(clean(row[key]) != row[key] for key in fields) or len(row['text']) > 16000 or any(len(row[key]) > 4096 for key in fields if key != 'text') or sum(len(row[key]) for key in fields) > 32768:
            raise ValueError('Карточку нельзя безопасно показать полностью. Действие недоступно.')
        return ('Урок: ' + row['key'] + '\nОбласть: ' + row['project'] + '\nКогда применять: ' + row['trigger'] +
                '\nИсточник: ' + clean(row.get('source_label', row['source'])) + ' (' + row['source'] + ')' +
                '\nСессия-источник: ' + (row['session_id'] or 'явное исправление пользователя') +
                '\nСостояние: ' + clean(row.get('state_label', row['state'])) + '\nСрок: ' + row['expires_at'] +
                '\n\nПолный текст:\n' + row['text'] + '\n\nУроки привязаны к проекту, не провайдеру: они могут отправляться выбранной модели, в том числе после смены провайдера. Не сохраняйте секреты и чувствительные данные.')

    def show_lesson(self):
        from prompt_toolkit.widgets import Dialog, TextArea, Button
        identifier = self.lesson_choices.current_value
        row = self.lesson_rows[identifier]
        try:
            text = self.lesson_detail(row)
        except ValueError as exc:
            self.notice(str(exc)); return
        self.selected_lesson = dict(row)
        self.lesson_preview = TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True)
        back = button('Назад', handler=self.open_learning)
        self.picker = dialog(title='Карточка урока', body=self.lesson_preview,
                             buttons=[back, button('Подтвердить', handler=lambda: self.lesson_confirmation('confirm')),
                                      button('Отключить', handler=lambda: self.lesson_action('disable')),
                                      button('Удалить', handler=lambda: self.lesson_confirmation('forget'))], with_background=True)
        self.app.layout.focus(back); self.app.invalidate()

    def lesson_confirmation(self, action):
        from prompt_toolkit.widgets import Dialog, TextArea, Button
        try:
            text = self.lesson_detail(self.selected_lesson)
        except ValueError as exc:
            self.notice(str(exc)); return
        warning = ('Подтверждение разрешает применять этот урок к будущим задачам данного проекта и передавать выбранной модели. Проверьте текст и личные данные.'
                   if action == 'confirm' else 'Удаление стирает этот локальный урок. Оно не отменяет изменения файлов и не удаляет уже отправленные модели данные.')
        body = TextArea(text=warning + '\n\n' + text, read_only=True, scrollbar=True, wrap_lines=True)
        cancel = button('Отмена', handler=self.show_lesson)
        self.picker = dialog(title='Подтвердить урок?' if action == 'confirm' else 'Удалить урок?', body=body,
                             buttons=[cancel, button('Подтвердить' if action == 'confirm' else 'Удалить', handler=lambda: self.lesson_action(action))], with_background=True)
        self.app.layout.focus(cancel); self.app.invalidate()

    def lesson_action(self, action):
        size = self.app.output.get_size()
        if self.state.busy or size.columns < 40 or size.rows < 12:
            self.notice('Увеличьте терминал и дождитесь завершения задачи для управления уроками.'); self.close_theme_picker(); return
        row = self.selected_lesson
        callback = getattr(self.agent, 'learning_action', None)
        if not callable(callback) or not isinstance(row.get('fingerprint'), str):
            self.notice('Безопасное подтверждение версии урока недоступно. Действие не выполнено.'); self.open_learning(); return
        try:
            result = callback(action, row['id'], row['fingerprint'])
            self.notice(clean(result))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.close_theme_picker()
            self.notice(str(exc) + ' Откройте /learn и проверьте карточку заново.')
            return
        self.open_learning()

    def _managed_external_unavailable(self):
        if getattr(self.args, '_managed_layout', None):
            self.notice('Управляемая Python-копия: внешние native/host проверки отключены. /workspace — границы.')
            return True
        return False

    def show_claude(self):
        if not self._managed_external_unavailable():
            return super().show_claude()

    def select_claude(self):
        if not self._managed_external_unavailable():
            return super().select_claude()

    def claude_login_plan(self):
        if not self._managed_external_unavailable():
            return super().claude_login_plan()

    def start_claude_check(self, *, working_copy=False):
        if not self._managed_external_unavailable():
            return super().start_claude_check(working_copy=working_copy)

    def import_allowed(self):
        ""
        return getattr(self.args, '_managed_layout', None) is None and \
            getattr(self.args, '_managed_office_contract', None) is None

    def managed_session(self):
        from .connections import managed_profile
        return bool(getattr(self.args, 'office_config', None) or
                    self.connection_info.get('source', '').startswith('HOST') or
                    (self.config_path is not None and managed_profile(self.config_path)))

    def project_path_dialog(self):
        from prompt_toolkit.widgets import TextArea, Dialog, Button, Label
        from prompt_toolkit.layout import HSplit
        self.project_input = TextArea(text=self.project, multiline=False, wrap_lines=False)
        self.picker = dialog(title='Добавить папку проекта', body=HSplit([Label('Путь к папке проекта. ~ поддерживается; новую папку создам, если её родитель есть. Ничего не перемещается.'), self.project_input]),
                             buttons=[button('Продолжить', handler=lambda: self.preview_project(self.project_input.text)),
                                      button('Отмена', handler=self.close_theme_picker)], with_background=True)
        self.app.layout.focus(self.project_input); self.app.invalidate()

    def preview_project(self, value):
        reason = self.navigation_blocker()
        if reason:
            self.notice(reason); return
        if getattr(self.args, '_managed_layout', None):
            self.notice('Управляемая Python-копия: проект фиксирован; внешние host/native переходы отключены. /workspace — границы.'); return
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from .connections import validate_project
        from prompt_toolkit.widgets import Dialog, Button, TextArea
        if self.state.busy or (self.agent is not None and self.office_window()):
            self.notice('Смена проекта сейчас недоступна.'); self.close_theme_picker(); return
        wanted = os.path.expanduser(str(value or '').strip())
        if wanted and not os.path.exists(wanted) and os.path.isdir(os.path.dirname(os.path.abspath(wanted))):
            try:
                os.mkdir(wanted)                           # «+ Добавить папку проекта»: a new project folder
                self._toast('Создана папка ' + wanted, 3)
            except OSError as exc:
                self.close_theme_picker(); self.notice('Папку не создать: ' + str(exc)); return
        try:
            target = validate_project(value)
        except ValueError as exc:
            self.close_theme_picker()
            self.notice(str(exc)); return
        self.project_target = str(target)
        text = 'Папка: ' + self.project_target
        if self.agent is None:
            text += '\nМодель не подключена. Меняется только выбранная папка; сессия не создаётся.'
        else:
            text += '\nНовая сессия с той же моделью: ' + self.model + '\nСтарый диалог не переносится. Запись файлов и команды снова требуют подтверждений. Режим single.'
        text += '\nПодтверждённые уроки выбранного проекта могут отправляться выбранной модели, в том числе после смены провайдера. Не сохраняйте секреты и чувствительные данные.'
        text += '\nЧерновики остаются отдельно по проектам в памяти этого запуска. Модель не вызывается.'
        self.project_preview = TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True)
        self.project_cancel = button('Отмена', handler=self.close_theme_picker)
        self.picker = dialog(title='Перейти в проект?', body=self.project_preview,
                             buttons=[self.project_cancel, button('Перейти', handler=self.confirm_project)], with_background=True)
        self.app.layout.focus(self.project_cancel); self.app.invalidate()

    def confirm_project(self):
        reason = self.navigation_blocker()
        if reason:
            self.notice(reason); return
        if getattr(self.args, '_managed_layout', None):
            self.notice('В управляемой копии проект фиксирован; другой путь не открыт.'); return
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from .connections import validate_project
        if self.state.busy or (self.agent is not None and self.office_window()):
            self.close_theme_picker(); return
        size = self.app.output.get_size()
        if size.columns < 40 or size.rows < 12:
            self.notice('Увеличьте терминал для просмотра смены проекта.'); self.close_theme_picker(); return
        try:
            target = str(validate_project(self.project_target))
        except ValueError as exc:
            self.notice(str(exc)); self.close_theme_picker(); return
        if self.agent is None:
            self.project_drafts[self.project] = self.editor.text
            self.project = target
            self.args.project = __import__('pathlib').Path(target)
            self.editor.text = self.project_drafts.get(target, '')
            self.pending_import = None
            self.args._pending_import = None
            self.close_theme_picker()
            self.notice('Выбран проект: ' + os.path.basename(target.rstrip('/')) + '. Сессия ещё не создана.')
        else:
            self.exit_with_draft(result={'project': target, 'from_project': self.project, 'draft': self.editor.text})

    def show_host(self):
        if getattr(self.args, '_managed_layout', None):
            self.notice('Управляемая Python-копия: проект фиксирован; внешние host/native переходы отключены. /workspace — границы.'); return
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from .handoff import discover_host, DISCLOSURE
        from .connections import managed_profile
        from prompt_toolkit.widgets import TextArea
        if self.agent is not None or getattr(self.args, 'office_config', None) or (self.config_path and managed_profile(self.config_path)):
            self.notice('Активная сессия не переключается. Откройте HOST отдельно для выбора main; история и маршрут сохранены.')
            return
        if self.state.busy:
            return
        self.handoff_host = discover_host(self.project)
        cancel = self.handoff_cancel = button('Отмена', handler=self.close_theme_picker)
        buttons = [cancel]
        if self.handoff_host is not None:
            self.handoff_open = button('Открыть HOST', handler=self.accept_host)
            buttons.append(self.handoff_open)
        text = (DISCLOSURE + '\n\nКомплект: ' + clean(str(self.handoff_host.package)) + '\nПроект (cwd): ' + clean(str(self.handoff_host.cwd)) + '\nEntry: host.cli:app · тот же Python.\nИсходники совпадают с закреплённым снимком комплекта; это не проверка подписи издателя.') if self.handoff_host else 'Проверенный комплект HOST, его ресурсы или готовые зависимости отсутствуют либо изменены. Случайная команда из PATH и старые папки не запускаются. Установите полный совместимый комплект; автоматическая установка здесь не выполняется.'
        self.handoff_preview = TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True)
        self.handoff_dialog = dialog(title='Переход в HOST', body=self.handoff_preview, buttons=buttons, with_background=True)
        self.handoff_rendered = False
        self.picker = self.handoff_dialog
        self.app.layout.focus(cancel)
        self.app.invalidate()

    def accept_host(self):
        if getattr(self.args, '_managed_layout', None):
            self.notice('Управляемая Python-копия: проект фиксирован; внешние host/native переходы отключены. /workspace — границы.'); return
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from .connections import managed_profile
        if self.config_path and managed_profile(self.config_path):
            return
        if self.agent is not None or self.state.busy or getattr(self.args, 'office_config', None):
            return
        size = self.app.output.get_size()
        if self.picker is None or self.picker is not getattr(self, 'handoff_dialog', None) or not getattr(self, 'handoff_rendered', False) or size.columns < 40 or size.rows < 12:
            return
        from .handoff import discover_host
        current = discover_host(self.project)
        if current is None or current != getattr(self, 'handoff_host', None):
            self.close_theme_picker()
            self.notice('HOST изменился или недоступен. Переход отменён.')
            return
        self.exit_with_draft(result={'host_handoff': current, 'draft': self.editor.text})

    def _recovery_load(self, read, display_result):
        """Only bounded backend reads run off-loop; dismissed results never reopen UI."""
        from prompt_toolkit.widgets import Label
        if self.state.closing or self.pending is not None:
            return
        if getattr(self, 'recovery_thread', None) is not None and self.recovery_thread.is_alive():
            self.notice('Предыдущее локальное чтение ещё завершается.'); return
        cancel = button('Отмена', handler=self.close_theme_picker)
        loading = dialog(title='Сохранённые результаты', body=Label('Чтение локального снимка…'), buttons=[cancel], with_background=False)
        self.picker = loading
        self._picker_floats = self.picker      # floats over the conversation, like the model menu
        generation = self.recovery_generation
        binding = (self.project, self.session_id)
        self.app.layout.focus(cancel); self.app.invalidate()
        def work():
            try:
                result = read()
            except Exception:
                result = None  # raw filesystem/database diagnostics may expose private data
            def done():
                if (self.state.closing or self.pending is not None or self.picker is not loading or
                        self.recovery_generation != generation or (self.project, self.session_id) != binding):
                    return
                if result is None:
                    self.close_theme_picker()
                    self.notice('Сохранённый результат недоступен, изменился или не прошёл безопасную проверку.')
                else:
                    display_result(result)
            self._dispatch(done)
        self.recovery_thread = threading.Thread(target=work, daemon=True)
        self.recovery_thread.start()

    def open_recovery(self):
        from prompt_toolkit.widgets import TextArea
        if self.agent is None or not callable(getattr(self.agent, 'action_recovery_view', None)):
            self.open_saved_recovery(); return
        close = button('Закрыть', handler=self.close_theme_picker)
        actions = [close, button('Журнал действий', handler=self.open_action_journal)]
        if self.routing_adapter is not None:
            actions.append(button('Патчи исполнителей', handler=self.open_saved_recovery))
        summary = self._recovery_summary(actions)
        from .transcript_style import HINT, DiffLexer
        self.picker = dialog(title='Разбор прерванной работы', body=TextArea(text=summary + 'Журнал только текущей сессии. Просмотр ничего не исполняет и не отправляет модели. «Журнал действий» — все записи; неизвестный исход можно явно признать без повтора: это не означает ни успех, ни неисполнение. Исполнители офиса здесь не восстанавливаются.\n\n' + HINT + 'Tab кнопки · Enter нажать · Esc закрыть · Tab до текста, затем PgUp/PgDn листать', read_only=True, scrollbar=True, wrap_lines=True,
                             lexer=DiffLexer()), buttons=actions, with_background=False)
        self._picker_floats = self.picker
        # The one safe next step is focused when there is one (it only opens the record; nothing is resolved).
        self.app.layout.focus(actions[1] if len(actions) > 2 and actions[1].text.startswith('Разобрать') else close); self.app.invalidate()

    def _recovery_summary(self, actions):
        """What blocks the session, in plain words, plus a direct way to that one record. Nothing is resolved here."""
        try:
            view = self.agent.action_recovery_view()
        except Exception:  # noqa: BLE001 - the journal button still works
            return ''
        if not isinstance(view, dict) or view.get('session_id') != self.session_id:
            return ''
        if not view.get('blocked'):
            return 'Сейчас ничего не блокирует отправку сообщений.\n\n'
        rows = [row for row in view.get('actions', []) if isinstance(row, dict) and row.get('state') in ('prepared', 'started')]
        if not rows:
            return 'Есть неразобранные действия: откройте «Журнал действий».\n\n'
        row = rows[0]
        if row.get('kind') == 'provider' and row.get('state') == 'started':
            what = _explain_provider(row.get('reason'))[0] if row.get('reason') else 'Причина не записана (старая сессия или прерывание).'
            text = ('БЛОКИРУЕТ: запрос к модели с неизвестным исходом.\n'
                    'Что произошло: ' + what + '\n'
                    'Известно: инструменты по этому запросу не запускались, ответ не записан.\n'
                    'Неизвестно: обработал ли сервер запрос.\n'
                    'Безопасный шаг: «Разобрать этот запрос» → «Признать неизвестный исход» → подтвердить. '
                    'Запрос не повторяется; после этого можно отправить сообщение снова.\n\n')
        else:
            text = ('БЛОКИРУЕТ: ' + ('подготовленное, но не начатое действие' if row.get('state') == 'prepared' else 'действие с неизвестным исходом')
                    + ' · ' + clean(str(row.get('tool_name') or row.get('kind')))[:48] + '.\n'
                    'Безопасный шаг: «Разобрать эту запись» и выбрать решение; ничего не выполняется без отдельного подтверждения.\n\n')
        identifier = row.get('action_id')
        if isinstance(identifier, str) and isinstance(row.get('fingerprint'), str):
            def open_row(row=row, identifier=identifier):
                self.action_rows = {identifier: {key: row.get(key) for key in ('action_id', 'kind', 'tool_name', 'state', 'fingerprint', 'can_continue', 'can_discard', 'can_acknowledge', 'reason')}}
                self.inspect_journal_action(identifier)
            actions.insert(1, button('Разобрать этот запрос' if row.get('kind') == 'provider' else 'Разобрать эту запись', handler=open_row))
        return text

    def open_action_journal(self):
        if self.agent is None or self.state.busy or self.pending is not None or self.state.closing:
            self.notice('Журнал действий доступен после завершения текущего вызова.'); return
        self._recovery_load(self.agent.action_recovery_view, self._action_journal)

    def _action_journal(self, view):
        from prompt_toolkit.widgets import TextArea, RadioList
        from prompt_toolkit.layout import HSplit
        if (not isinstance(view, dict) or view.get('schema_version') != 1 or view.get('scope') != 'current_session' or view.get('session_id') != self.session_id):
            self.close_theme_picker(); self.notice('Журнал не соответствует текущей сессии.'); return
        labels = {'prepared': 'не начато', 'started': 'исход неизвестен', 'completed': 'ответ записан, повтор запрещён',
                  'closed_without_execution': 'закрыто без исполнения', 'unknown_acknowledged': 'неизвестный исход признан, повтор запрещён'}
        self.action_rows = {}
        lines = ['Только текущая сессия: ' + self.session_id,
                 'Неизвестный исход не означает неисполнение. Записанный ответ не доказывает успех задачи; вызов не повторяется.',
                 'Tab / Shift+Tab — переход между текстом, списком и кнопками; стрелки — выбор записи; Enter — кнопка; Esc — закрыть.',
                 'После одного выбранного действия цикл модели НЕ запускается.',
                 'Запрос модели с неизвестным исходом: ответ не был надёжно записан. Это не доказательство, что сервер не обработал запрос.',
                 'Есть неразобранные действия.' if view.get('blocked') else 'Неразобранных действий нет.']
        if getattr(self.args, '_managed_layout', None):
            lines.append('В управляемой копии продолжение подготовленного действия отключено. Можно просмотреть или закрыть запись без повтора; resume диалога выполняется отдельно; для Office нужны неизменный runtime и подтверждённое безопасное состояние.')
        choices = []
        for row in view.get('actions', [])[:32]:
            identifier = row.get('action_id')
            if not isinstance(identifier, str) or not isinstance(row.get('fingerprint'), str):
                continue
            self.action_rows[identifier] = {key: row.get(key) for key in ('action_id', 'kind', 'tool_name', 'state', 'fingerprint', 'can_continue', 'can_discard', 'can_acknowledge', 'reason')}
            label = clean(identifier)[:12] + ' · ' + clean(str(row.get('tool_name') or ('Запрос модели' if row.get('kind') == 'provider' else row.get('kind'))))[:48] + ' · ' + labels.get(row.get('state'), 'неизвестно')
            choices.append((identifier, label))
        if view.get('truncated'):
            lines.append('Показан ограниченный список с приоритетом неразобранных записей; blocked учитывает весь журнал.')
        text = TextArea(text='\n'.join(lines), read_only=True, scrollbar=True, wrap_lines=True)
        close = button('Закрыть', handler=self.close_theme_picker)
        actions = [close, button('Обновить', handler=self.open_action_journal)]
        body = text
        if choices:
            self.action_choices = RadioList(choices)
            body = HSplit([text, self.action_choices])
            actions.append(button('Выбрать действие', handler=lambda: self.inspect_journal_action(self.action_choices.current_value)))
        else:
            text.text += '\nЗаписей нет.'
        self.picker = dialog(title='Журнал текущей сессии', body=body, buttons=actions, with_background=False)
        self._picker_floats = self.picker      # floats over the conversation, like the model menu
        self.app.layout.focus(close); self.app.invalidate()

    def inspect_journal_action(self, identifier):
        from prompt_toolkit.widgets import TextArea
        row = getattr(self, 'action_rows', {}).get(identifier)
        if not row or self.state.busy or self.pending is not None or self.state.closing:
            return
        self.journal_row = dict(row)
        from .tool_labels import JOURNAL_KINDS, JOURNAL_STATES, journal_word
        text = ('ID: ' + clean(identifier) + '\nСостояние: ' + clean(journal_word(row.get('state'), JOURNAL_STATES)) +
                '\nТип: ' + clean(journal_word(row.get('kind'), JOURNAL_KINDS)) + '\nИнструмент: ' + clean(str(row.get('tool_name') or 'не применимо')) +
                '\nНикакого автоматического повтора: запросы к модели, расширения и служебные действия здесь не продолжаются.' +
                (('\nЧто произошло: ' + _explain_provider(row.get('reason'))[0] + '\nТехническая причина: ' + clean(str(row.get('reason')))[:240]) if row.get('kind') == 'provider' and row.get('reason') else '') +
                ('\nЭто запрос к модели с неподтверждённым результатом. «Признать неизвестный исход» закрывает разбор записи, но не повторяет запрос и не подтверждает его успех.' if row.get('kind') == 'provider' and row.get('state') == 'started' else ''))
        close = button('Назад', handler=self.open_action_journal)
        actions = [close]
        if not getattr(self.args, '_managed_layout', None) and row.get('can_continue') is True and row.get('state') == 'prepared' and row.get('kind') == 'tool':
            actions.append(button('Выполнить не начатое действие', handler=lambda: self.confirm_journal_action('continue')))
        if row.get('can_discard') is True and row.get('state') == 'prepared':
            actions.append(button('Закрыть без исполнения', handler=lambda: self.confirm_journal_action('discard_prepared')))
        if row.get('can_acknowledge') is True and row.get('state') == 'started':
            actions.append(button('Признать неизвестный исход', handler=lambda: self.confirm_journal_action('acknowledge_unknown')))
        self.picker = dialog(title='Сохранённое действие', body=TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True), buttons=actions, with_background=False)
        self._picker_floats = self.picker      # floats over the conversation, like the model menu
        # One possible decision: it is focused (it opens a confirmation; nothing is resolved by this Enter).
        self.app.layout.focus(actions[1] if len(actions) == 2 else close); self.app.invalidate()

    def confirm_journal_action(self, action):
        if action == 'continue' and getattr(self.args, '_managed_layout', None):
            self.notice('Продолжение подготовленного действия в управляемой копии отключено; инструмент и модель не запущены.'); return
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from prompt_toolkit.widgets import TextArea
        row = dict(getattr(self, 'journal_row', {}))
        rules = {'continue': ('can_continue', 'prepared'), 'discard_prepared': ('can_discard', 'prepared'), 'acknowledge_unknown': ('can_acknowledge', 'started')}
        if action not in rules or self.state.busy or self.pending is not None or self.state.closing:
            return
        capability, state = rules[action]
        if row.get(capability) is not True or row.get('state') != state or (action == 'continue' and row.get('kind') != 'tool'):
            return
        descriptions = {
            'continue': 'Сначала потребуется отдельное свежее подтверждение полных аргументов. Только после него разрешено выполнить ровно одно доказанно не начатое действие. Цикл модели не запускается.',
            'discard_prepared': 'Закрыть запись как НЕ ИСПОЛНЕНО. Инструмент и модель не запускаются.',
            'acknowledge_unknown': 'Признать неизвестный исход. Это НЕ утверждение об успехе или неисполнении. Эта запись не будет выполнена повторно. Для новых записей блокируются только распознанные точные повторы; старые запросы модели могут быть неизвестны. Инструмент и модель не запускаются.'}
        from .tool_labels import JOURNAL_STATES, journal_word
        preview = TextArea(text='ID: ' + clean(str(row.get('action_id'))) + '\nСессия: ' + self.session_id + '\nПроект: ' + self.project + '\nМодель: ' + self.model + '\nСостояние: ' + journal_word(state, JOURNAL_STATES) + '\n' + descriptions[action], read_only=True, scrollbar=True, wrap_lines=True)
        cancel = button('Отмена', handler=self.close_theme_picker)
        def accept():
            size = self.app.output.get_size()
            if ((self.project, self.session_id) != binding or self.picker is not request or not self.journal_consent_rendered or self.state.busy or self.pending is not None or self.state.closing or size.columns < 40 or size.rows < 12):
                return
            self.close_theme_picker()
            self.terminal.cancel_event.clear()
            self.state.busy = True
            self.worker = threading.Thread(target=self._journal_work, args=(action, row), name='unicore-action-resolution', daemon=False)
            self.worker.start(); self.app.invalidate()
        binding = (self.project, self.session_id)
        apply = button({'continue': 'Выполнить действие', 'discard_prepared': 'Закрыть без исполнения', 'acknowledge_unknown': 'Признать неизвестный исход'}[action], handler=accept)
        request = dialog(title='Решение по одной записи', body=preview, buttons=[cancel, apply], with_background=False)
        self.journal_consent = request
        self.journal_consent_rendered = False
        self.journal_preview, self.journal_apply = preview, apply
        self.picker = request
        self._picker_floats = self.picker      # floats over the conversation, like the model menu
        self.app.layout.focus(cancel); self.app.invalidate()

    def _journal_work(self, action, row):
        if getattr(self, 'claude_selected', False):
            self._dispatch(lambda: self._finished(None, 'Claude live отключён; продолжение старого действия запрещено.')); return
        result, error = None, None
        try:
            if action == 'continue':
                result = self.agent.continue_prepared(row['action_id'], row['fingerprint'], approve=self.terminal.approve)
            else:
                result = self.agent.resolve_action(row['action_id'], row['fingerprint'], resolution=action)
        except BaseException:
            error = 'Действие не подтверждено или журнал изменился. Откройте /recover: исход нельзя угадывать.'
        def done():
            from .tool_labels import JOURNAL_STATES, journal_word
            self.state.busy = False
            if error:
                self.notice(error)
            elif isinstance(result, dict) and result.get('schema_version') == 1 and result.get('action_id') == row['action_id']:
                outcome = ('Ответ действия сохранён; проверьте результат. Это не подтверждение успеха задачи.' if result.get('state') == 'completed' else 'Запись: ' + clean(journal_word(result.get('state'), JOURNAL_STATES))[:96] + '.')
                self.recovery_pending = self._recovery_blocked_now()
                if not self.recovery_pending:
                    if row.get('kind') == 'provider' and result.get('state') == 'unknown_acknowledged':
                        self._settle_draft_after_ack()
                    self._restore_draft(getattr(self, 'blocked_draft', ''))
                self.notice(outcome + ' Цикл модели не запускался.' + (
                    '' if self.recovery_pending else ' Журнал разобран. ' + (
                        'Сообщение возвращено в поле ввода — Enter, чтобы отправить.' if self.editor.text == getattr(self, 'blocked_draft', None) and self.editor.text
                        else 'Можно отправлять: Enter.')))
            if self.state.closing:
                self.exit_with_draft(result=0)
            else:
                self.app.invalidate()
        self._dispatch(done)

    def open_saved_recovery(self):
        if self.routing_adapter is None or self.agent is None:
            self.notice('Сохранённые дочерние результаты недоступны: нужен текущий Ultra-координатор. Другие сессии не сканируются.')
            return
        self._recovery_load(self.routing_adapter.recovery_inventory, self._recovery_inventory)

    def _recovery_inventory(self, view):
        from prompt_toolkit.widgets import TextArea, RadioList
        if not isinstance(view, dict) or view.get('schema_version') != 1 or view.get('scope') != 'current_parent_durable_metadata':
            self.close_theme_picker(); self.notice('Формат сохранённых данных не поддерживается.'); return
        self.recovery_rows = {}
        lines = ['Только дочерние задачи текущей родительской сессии.',
                 'Сохранённые статусы не отражают текущее дерево; живой процесс не проверялся. Ничего не применяется и не отправляется модели.']
        choices = []
        for row in view.get('children', [])[:32]:
            identifier = row.get('session_id')
            status = row.get('status')
            snapshot = row.get('snapshot_id')
            if not isinstance(identifier, str) or not isinstance(status, str):
                continue
            lines.append(clean(identifier)[:64] + ' · сохранённое состояние: ' + clean(status)[:32])
            if row.get('preview_eligible') is True and status in ('failed', 'cancelled') and isinstance(snapshot, str) and len(snapshot) == 64:
                self.recovery_rows[identifier] = dict(row)
                choices.append((identifier, clean(identifier)[:12] + ' · ' + clean(status)))
        if not view.get('children'):
            lines.append('Сохранённых дочерних задач нет.')
        if view.get('truncated'):
            lines.append('Показан ограниченный список, не вся история.')
        lines.append('Просмотр diff возможен только для failed/cancelled. Проверка секретов не гарантирует обнаружение неизвестных секретов.')
        text = TextArea(text='\n'.join(lines), read_only=True, scrollbar=True, wrap_lines=True)
        close = button('Закрыть', handler=self.close_theme_picker)
        actions = [close]
        body = text
        if choices:
            from prompt_toolkit.layout import HSplit
            self.recovery_choices = RadioList(choices)
            body = HSplit([text, self.recovery_choices])
            actions.append(button('Просмотреть diff', handler=lambda: self.confirm_recovery_preview(self.recovery_choices.current_value)))
        self.picker = dialog(title='Сохранённые результаты · не восстановление', body=body, buttons=actions, with_background=False)
        self._picker_floats = self.picker      # floats over the conversation, like the model menu
        self.app.layout.focus(close); self.app.invalidate()

    def confirm_recovery_preview(self, identifier):
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from prompt_toolkit.widgets import TextArea
        row = getattr(self, 'recovery_rows', {}).get(identifier)
        if not row or self.pending is not None or self.state.closing:
            return
        text = ('Локально показать сохранённый diff задачи ' + clean(identifier) + ' (' + clean(row['status']) + ').\n'
                'Это архивный артефакт: актуальность и применимость неизвестны. Никаких изменений файлов, повторных запусков или отправки модели.\n'
                'Проверка секретов может пропустить неизвестные секреты. Не пересылайте содержимое без проверки.')
        preview = TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True)
        cancel = button('Отмена', handler=self.close_theme_picker)
        def accept():
            size = self.app.output.get_size()
            if self.picker is not request or self.pending is not None or self.state.closing or size.columns < 40 or size.rows < 12:
                return
            if not self.recovery_consent_rendered:
                return
            self._recovery_load(lambda: self.routing_adapter.preview_saved_child(identifier, expected_snapshot_id=row['snapshot_id']), self._recovery_preview)
        show = button('Показать', handler=accept)
        request = dialog(title='Просмотр сохранённого diff', body=preview, buttons=[cancel, show], with_background=False)
        self.recovery_consent = request
        self.recovery_consent_rendered = False
        self.recovery_consent_text, self.recovery_consent_show = preview, show
        self.recovery_cancel = cancel
        self.picker = request
        self._picker_floats = self.picker      # floats over the conversation, like the model menu
        self.app.layout.focus(cancel); self.app.invalidate()

    def _recovery_preview(self, view):
        from prompt_toolkit.widgets import TextArea
        if (not isinstance(view, dict) or view.get('schema_version') != 1 or view.get('artifact') != 'saved_changes_patch' or
                view.get('status') not in ('failed', 'cancelled') or not isinstance(view.get('text'), str)):
            self.close_theme_picker(); self.notice('Формат сохранённого diff не поддерживается.'); return
        prefix = ('СОХРАНЁННЫЙ DIFF · актуальность неизвестна · качество не проверено\n'
                  'Не применяется, не восстанавливает задачу, не отправляется модели.\n'
                  'Проверка не гарантирует отсутствие неизвестных секретов.\nSHA256 сохранённых байтов (не очищенного отображения): ' + clean(str(view.get('sha256', '')))[:64] + '\n')
        if view.get('truncated'):
            prefix += 'Показан ограниченный фрагмент; это не полный diff.\n'
        preview_text = TextArea(text=prefix + '\n' + clean(view['text'][:32768]), read_only=True, scrollbar=True, wrap_lines=True)
        back = button('Назад', handler=self.open_saved_recovery)
        close = button('Закрыть', handler=self.close_theme_picker)
        self.picker = dialog(title='Архивный diff · только чтение', body=preview_text, buttons=[close, back], with_background=False)
        self._picker_floats = self.picker      # floats over the conversation, like the model menu
        self.recovery_text = preview_text
        self.app.layout.focus(close); self.app.invalidate()

    def show_routes(self):
        """Observe cached validated metadata, never query the provider or Office bridge."""
        from prompt_toolkit.widgets import TextArea, RadioList
        from .ultra import UltraError
        from prompt_toolkit.layout import HSplit
        lines = ['Main: ' + self.model if self.agent is not None else 'Main: модель не подключена.',
                 'Снимок конфигурации, не проверка доступности или возможностей модели.',
                 'Маршруты повторно проверяются при отправке задачи; показан последний сохранённый в памяти снимок.',
                 'Office route — псевдоним; фактическая модель за ним здесь не подтверждена.',
                 'Наблюдаемые состояния — не оценка качества, тестов или стоимости.']
        if self.modes.mode == 'single':
            lines.append('Режим single: вызовы helpers заблокированы. Ограничение не включает multi автоматически.')
        elif not self.modes.available:
            lines.append('Multi недоступен в этом запуске.')
        view = None
        if self.routing_adapter is not None:
            try:
                view = self.routing_adapter.routing_view()
                if not isinstance(view, dict) or view.get('schema_version') != 1 or view.get('snapshot') != 'cached_configuration_not_live':
                    view = None
            except (ValueError, RuntimeError, UltraError):
                view = None
        close = button('Закрыть', handler=self.close_theme_picker)
        buttons = [close, button('Обновить отображение', handler=self.show_routes)]
        choices = []
        if view is None:
            lines.append('Метаданные helper-маршрутов недоступны в этом запуске; main не переключается.')
        else:
            self.route_view_snapshot = view
            preferred = view.get('preferred_helper_route')
            statuses = {'none': 'нет', 'configured': 'задано в этой сессии', 'stale': 'маршрут больше не разрешён', 'unavailable': 'недоступно'}
            lines.append('Ограничение helper: ' + clean(str(preferred or 'нет')) + ' · ' + statuses.get(view.get('preference_status'), 'неизвестно'))
            for row in view.get('routes', [])[:16]:
                route = row.get('route')
                label = clean(str(row.get('requested_model', 'неизвестно')))[:128]
                limits = 'context=' + str(row.get('context_window', '?')) + ', output=' + str(row.get('max_output', '?')) + ', slots=' + str(row.get('slots', '?'))
                lines.append(clean(str(route or label))[:128] + ' · запрошенная модель/alias: ' + label + '\n  Лимиты конфигурации: ' + clean(limits) + '; доступность не проверена.')
                if view.get('source') == 'host_office' and isinstance(route, str) and 0 < len(route) <= 128:
                    choices.append((route, clean(route)))
            for row in view.get('executors', [])[:4]:
                lines.append(clean(str(row.get('label', 'исполнитель')))[:64] + ' · включён вами · версия ' + clean(str(row.get('version', '?')))[:32] + '\n  Работает на вашей подписке Claude; задачи получает по выбору основного агента.')
            lines.append('Наблюдения в этом запуске (не полная история сессии):')
            children = view.get('children', [])
            if not children:
                lines.append('Запусков дочерних исполнителей пока не наблюдалось.')
            reasons = {'explicit_task': 'явный route в задаче', 'inherited_profile': 'профиль основного исполнителя', 'user_session_constraint': 'ограничение текущей сессии'}
            for child in children[-32:]:
                routing = child.get('routing') or {}
                lines.append(clean(str(child.get('session_id') or 'без сессии'))[:12] + ' · ' +
                             clean(str(routing.get('route') or routing.get('requested_model') or 'route неизвестен'))[:128] + ' · ' +
                             self.phase_label(str(child.get('status', 'неизвестно'))) + '\n  Причина: ' +
                             reasons.get(routing.get('selection_reason'), 'не наблюдалась') + '; качество не проверено.')
            if view.get('children_trimmed') or len(children) > 32:
                lines.append('Показан ограниченный хвост наблюдений; это не суммарная статистика.')
            if choices and not self.state.busy and self.agent is not None:
                self.route_choices = RadioList(choices)
                buttons.append(button('Ограничить', handler=lambda: self.preview_route_constraint(self.route_choices.current_value)))
            if preferred is not None and view.get('source') == 'host_office' and not self.state.busy:
                buttons.append(button('Снять', handler=lambda: self.preview_route_constraint(None)))
        self.route_text = TextArea(text='\n'.join(lines), read_only=True, scrollbar=True, wrap_lines=True)
        body = HSplit([self.route_text, self.route_choices]) if choices and not self.state.busy and self.agent is not None else self.route_text
        self.picker = dialog(title='Маршруты · наблюдения, не рейтинг', body=body, buttons=buttons, with_background=True)
        self.app.layout.focus(close)
        self.app.invalidate()

    def preview_route_constraint(self, route):
        from prompt_toolkit.widgets import TextArea
        if self.state.busy or self.agent is None or self.routing_adapter is None or self.pending is not None:
            return
        view = self.routing_adapter.routing_view()
        if view.get('source') != 'host_office':
            return
        routes = {row.get('route') for row in view.get('routes', [])}
        if route is not None and route not in routes:
            self.notice('Маршрут отсутствует в снимке. Откройте /routes снова.'); return
        target = clean(str(route)) if route is not None else 'Снять ограничение'
        text = ('Ограничить текущую сессию этим helper: ' + target if route is not None else target + '\nПосле снятия разрешены helper из Office allowlist; автоматического выбора нет.') + (
            '\nЭто жёсткое ограничение, не рекомендация и не автоматический выбор модели. '
            'Координатор по-прежнему обязан явно указать route в задаче. Несовпадение или устаревший route отклоняется без fallback.\n'
            'Проверяется только сохранённый allowlist; при реальном dispatch он проверяется повторно. '
            'Main, provider и pod не переключаются, ресурсы не запускаются.\n'
            'Ограничение действует только в этом запуске сессии; после выхода/resume его нужно задать заново. '
            'Office alias не подтверждает физическую модель; доступность, качество и стоимость не оценивались.')
        self.route_confirm_text = TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True)
        cancel = button('Отмена', handler=self.close_theme_picker)
        self.route_apply = button('Применить', handler=self.apply_route_constraint)
        self.route_consent = dialog(title='Ограничение helper текущей сессии', body=self.route_confirm_text, buttons=[cancel, self.route_apply], with_background=True)
        self.route_target = route
        self.route_consent_rendered = False
        self.picker = self.route_consent
        self.app.layout.focus(cancel)
        self.app.invalidate()

    def apply_route_constraint(self):
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude.'); return
        from .ultra import UltraError
        size = self.app.output.get_size()
        if self.state.busy or self.agent is None or self.pending is not None or self.routing_adapter is None:
            return
        if self.picker is None or self.picker is not self.route_consent or not self.route_consent_rendered or size.columns < 40 or size.rows < 12:
            return
        try:
            self.routing_adapter.set_preferred_route(self.route_target)
        except (ValueError, RuntimeError, UltraError):
            self.close_theme_picker()
            self.notice('Ограничение не изменено: маршрут недоступен, изменился или dispatch ещё выполняется.')
            return
        self.close_theme_picker()
        self.notice('Ограничение helper обновлено только для текущего запуска. Ничего не отправлено модели.')
        self.show_routes()

    def show_models(self, explicit_path=None):
        from .connections import inventory, inventory_lines
        from prompt_toolkit.widgets import RadioList, Dialog, Button, Label
        from prompt_toolkit.layout import HSplit
        if explicit_path in ('claude', 'Claude'):
            self.show_claude(); return
        self.profile_new_session = False
        if explicit_path == 'host':
            self.notice('Host: строгий каталог опубликованных весов доступен через новый managed Office запуск HOST с --model-source host. Текущая сессия и режим не изменены. Неизвестное происхождение весов блокирует запрос; fallback отсутствует.')
            return
        if explicit_path == 'general' or (explicit_path and explicit_path.startswith('general ')):
            explicit_path = explicit_path[len('general'):].strip() or None
            if self.agent is not None:
                if self.managed_session() or getattr(self.args, 'office_config', None):
                    self.notice('Связанный Office/managed project требует нового явного запуска; источник не изменён.')
                    return
                self.profile_new_session = True
        items = inventory(explicit_path or self.config_path, self.project)
        lines = ('General · Chat Completions compatible: локальная конфигурация, не проверка сети.\n'
                 'OpenAI и свои OpenAI-совместимые серверы: /models (F4) — окно выбора. Anthropic API не подключён.\n'
                 'Host · связанный каталог опубликованных весов; unknown блокируется.\n'
                 'Источник и Single/Multi выбираются независимо.\n' + inventory_lines(items))
        if getattr(self, 'claude_selected', False):
            lines = 'Выбран Claude experimental: live отключён; прежний профиль сохранён, но задачи ему не отправляются.\n' + lines
        if self.agent is not None and not self.profile_new_session:
            source = self.connection_info.get('source', '[unicore]')
            lines = f'Текущая сессия: {source} · {self.model} · профиль настроен. Доступность сейчас не проверялась.\n' + lines
            binding_view = self.connection_info.get('binding_view')
            if isinstance(binding_view, dict):
                lines += '\nКаталог: ' + clean(str(binding_view.get('published_model') or 'unknown'))
                lines += '\nPublication evidence: ' + clean(str(binding_view.get('eligibility') or 'unknown'))
                lines += '\nLicense metadata: ' + clean(str(binding_view.get('license_label') or 'unknown'))
                lines += '\nУдалённые загруженные веса и качество не аттестованы.'
            helpers = self.connection_info.get('helpers', [])
            if helpers:
                lines += '\nOffice allowlist (снимок запуска, не проверка доступности):\n' + '\n'.join(clean(route) for route in helpers)
            self.notice(lines + '\nClaude Code: /claude — experimental, live отключён.\nМаршрут активной сессии не переключается: выбор в /models начинает новую сессию с переносом разговора. В сессиях HOST main выбирается в HOST.\nУроки проекта могут отправляться выбранной модели, в том числе после смены провайдера. Не сохраняйте секреты и чувствительные данные.')
            return
        self.profile_choices = [item for item in items if item.selectable]
        if not self.profile_choices:
            self.picker = dialog(title='Подключение модели', body=Label(lines),
                                 buttons=[button('Отмена', handler=self.close_theme_picker), button('Claude (эксп.)', handler=self.show_claude), button('HOST', handler=self.show_host)], with_background=True)
            self.app.layout.focus(self.picker)
            self.app.invalidate()
            return
        self.profile_radio = RadioList([(index, item.model + ' · General compatible · ' + item.path.name)
                                       for index, item in enumerate(self.profile_choices)])
        self.picker = dialog(title='General · новая сессия',
                             body=HSplit([Label(lines), self.profile_radio,
                                          Label('Новая сессия: история, импорт и разрешения не переносятся. Файл профиля не изменяется. Сеть не проверяется до задачи.\nУроки проекта могут отправляться выбранной модели, включая смену провайдера. Не сохраняйте секреты и чувствительные данные.')]),
                             buttons=[button('Отмена', handler=self.close_theme_picker), button('Новая сессия', handler=self.choose_profile), button('Claude (эксп.)', handler=self.show_claude), button('HOST', handler=self.show_host)],
                             with_background=True)
        self.app.layout.focus(self.profile_radio)
        self.app.invalidate()

    def choose_profile(self):
        reason = self.navigation_blocker()
        if reason:
            self.notice(reason); return
        if getattr(self.args, "managed_office_fresh", False):
            self.notice("Office: основная модель закреплена HOST. Для другого маршрута нужен новый явный запуск; профиль не изменён."); return
        if getattr(self, 'claude_selected', False):
            self.notice('Сначала явно выйдите из Claude experimental через /claude. Профиль не изменён.'); return
        if self.state.busy or (self.agent is not None and not getattr(self, "profile_new_session", False)):
            return
        from .connections import read_profile, managed_profile, profile_fingerprint
        selected = self.profile_choices[self.profile_radio.current_value]
        profile, status = read_profile(selected.path)
        if profile is None or managed_profile(selected.path) or profile_fingerprint(profile) != selected.fingerprint:
            self.close_theme_picker()
            self.notice('Профиль изменился или требует HOST. Выбор отменён.')
            return
        self.exit_with_draft(result={'profile': selected.path, 'selected_profile': profile, 'model_source': 'general', 'project': self.project})

    def _paint_terminal_colors(self, background, text):
        ""
        if getattr(self, '_painted_colors', None) == (background, text) or not hasattr(self, 'app'):
            return
        self._painted_colors = (background, text)
        try:
            self.app.output.write_raw('\x1b]11;' + background + '\x07\x1b]10;' + text + '\x07')
        except Exception:  # noqa: BLE001 - colours are cosmetic
            pass

    def _restore_terminal_colors(self):
        if getattr(self, '_painted_colors', None) is None:
            return
        try:
            self.app.output.write_raw('\x1b]111\x07\x1b]110\x07')
            self.app.output.flush()
        except Exception:  # noqa: BLE001
            pass

    def style(self):
        """One Style object per theme. A new object on every call changes prompt_toolkit's invalidation hash,
        which forces a full-screen repaint on every keystroke (flicker, tens of kilobytes per key)."""
        palette = self.ui.palette
        from .typeface import style as typeface_style
        key = (getattr(self.ui, 'shown_theme', self.ui.theme), tuple(sorted(palette.items())), typeface_style())
        cached = getattr(self, '_style_cache', None)
        if cached is None or cached[0] != key:
            self._style_cache = cached = (key, self._build_style())
        return cached[1]

    def _build_style(self):
        from prompt_toolkit.styles import Style
        def rgb(value):
            return '#' + ''.join(f'{int(v):02x}' for v in value.split(';'))
        p = self.ui.palette
        theme = getattr(self.ui, 'shown_theme', self.ui.theme)
        self._paint_terminal_colors(rgb(p['background']), rgb(p['text']))
        bg, text, accent, dim = (rgb(p[key]) for key in ('background', 'text', 'accent', 'dim'))
        # Keep body text neutral and reserve bright accent for actionable focus.
        border = '#593333' if theme == 'host' else dim
        readable_dim = '#b7a4a0' if theme == 'host' else dim
        def blend(a, b, share):
            a, b = [int(v) for v in p[a].split(';')], [int(v) for v in p[b].split(';')]
            return '#' + ''.join(f'{round(x + (y - x) * share):02x}' for x, y in zip(a, b))
        code_bg = blend('background', 'text', 0.07)
        user_bg = blend('background', 'text', 0.06)      # your message sits on a faint panel
        bar_bg = blend('background', 'accent', 0.12)
        warm, hot, calm = '#e8a33d', '#d7263d', '#6cb4e4'      # yolo / yolo+ / plan read the same in every theme
        shade = '#' + ''.join(f'{int(v) * 3 // 5:02x}' for v in p['background'].split(';'))     # dialog shadows
        # a glowing accent rim, the title as a solid accent tab, and pill buttons.
        dlg_bg = blend('background', 'accent', 0.17)
        dlg_rim = blend('background', 'accent', 0.62)
        dlg_pill = blend('background', 'accent', 0.32)
        dlg_text = blend('text', 'accent', 0.08)
        def toward(base, color, share):
            a, b = [int(base[i:i + 2], 16) for i in (1, 3, 5)], [int(color[i:i + 2], 16) for i in (1, 3, 5)]
            return '#' + ''.join(f'{round(x + (y - x) * share):02x}' for x, y in zip(a, b))
        from .terminal_ui import LIGHT_THEMES
        light = theme in LIGHT_THEMES                    # a white or cream page: deep colours instead of pastel
        green, red = ('#7ee0a4', '#ff9a9a') if theme != 'matrix' else (text, readable_dim)
        if light:
            green, red = '#1b7a3a', '#b42318'
        from .terminal_ui import role_colors
        role = role_colors(theme, text, readable_dim)                     # what a colour means: terminal_ui.ROLE_COLORS
        panel = blend('background', 'text', 0.045)                        # the change panel under an edit
        panel_add, panel_del = toward(panel, green, 0.09), toward(panel, red, 0.09)
        user_band = blend('background', 'accent', 0.10)
        rules = {'': f'bg:{bg} {text}', 'header': f'{accent} bold',
                                'frame.border': border, 'frame.label': f'{text} bold',
                                'composer frame.border': accent, 'composer frame.label': f'{accent} bold',
                                'composer.placeholder': f'{readable_dim} italic', 'work.mark': f'{accent}',
                                'queue.chip': f'bg:{blend("background", "accent", 0.2)} {text}', 'queue.note': readable_dim,
                                'queue.button': f'bg:{blend("background", "accent", 0.1)} {text}',
                                'btw.me': f'bg:{dlg_bg} {accent} bold', 'btw.question': f'bg:{dlg_bg} {dlg_text} bold',
                                'btw.text': f'bg:{dlg_bg} {dlg_text}',
                                'queue.button.on': f'bg:{blend("background", "accent", 0.45)} {text} bold',
                                'background.note': readable_dim,
                                'background.flow': f'bg:{blend("background", "accent", 0.22)} {text} bold',
                                'background.run': f'bg:{blend("background", "text", 0.10)} {text}',
                                'background.ok': f'bg:{blend("background", "text", 0.06)} {green}',
                                'background.fail': f'bg:{blend("background", "text", 0.06)} {red}',
                                'button': f'bg:{blend("background", "text", 0.12)} {text}', 'button.arrow': f'bg:{blend("background", "text", 0.12)} {text}',
                                'status': f'noreverse bg:{bg} {readable_dim}', 'hint': readable_dim + ' nobold',
                                'text-area': f'bg:{bg} {text}', 'button.focused': f'bg:{accent} {bg} bold',
                                'completion-menu.completion': f'bg:{bg} {text}',
                                'completion-menu.completion.current': f'bg:{accent} {bg}',
                                'completion-menu.meta.completion': f'bg:{bg} {readable_dim}',
                                'completion-menu.meta.completion.current': f'bg:{accent} {bg}',
                                'menu.head': f'bg:{blend("background", "text", 0.10)} {readable_dim}',
                                'menu.head.query': f'bg:{blend("background", "text", 0.10)} {accent}',
                                'menu.foot': f'bg:{blend("background", "text", 0.10)} {readable_dim}',
                                'scrollbar.background': border, 'scrollbar.button': readable_dim,
                                'scrollbar.arrow': readable_dim,
                                'radio-list': text, 'radio-selected': f'{accent} bold', 'radio-checked': f'{accent}',
                                'dialog': f'bg:{dlg_bg} {dlg_text}', 'dialog.body': f'bg:{dlg_bg} {dlg_text}',
                                'dialog frame.border': f'bg:{dlg_bg} {dlg_rim}',
                                'dialog frame.label': f'bg:{accent} {bg} bold',
                                'tiles.chosen': f'bg:{dlg_bg} {accent}', 'tiles.gap': f'bg:{dlg_bg}',
                                'dialog.body text-area': f'bg:{dlg_bg} {dlg_text}',
                                'dialog text-area': f'bg:{dlg_bg} {dlg_text}',
                                'dialog button': f'bg:{dlg_pill} {text}', 'dialog button.arrow': f'bg:{dlg_pill} {accent} bold',
                                'dialog button.focused': f'bg:{accent} {bg} bold',
                                'dialog button.focused button.text': f'bg:{accent} {bg} bold',
                                'dialog button.focused button.arrow': f'bg:{accent} {bg} bold',
                                'dialog radio-list': f'bg:{dlg_bg} {dlg_text}', 'dialog radio-selected': f'bg:{dlg_pill} {text} bold',
                                'dialog radio-checked': f'{accent}',
                                'dialog scrollbar.background': f'bg:{dlg_pill}', 'dialog scrollbar.button': f'bg:{accent}',
                                'dialog hint': f'bg:{dlg_bg} {readable_dim}',
                                'sessions.head': f'bg:{dlg_bg} {accent} bold', 'sessions.row': f'bg:{dlg_bg} {dlg_text}',
                                'sessions.off': f'bg:{dlg_bg} {readable_dim}', 'sessions.selected': f'bg:{accent} {bg} bold',
                                'describe': f'bg:{dlg_bg} {dlg_text}', 'describe.mark': f'bg:{dlg_bg} {accent}',
                                'describe.rule': f'bg:{dlg_bg} {dlg_pill}',
                                'orchestration.header': f'{accent} bold', 'pad': f'bg:{bg}', 'activity': f'bg:{bg} {accent}',
                                'transcript.inline.code': f'bg:{code_bg} {role["shell"]}', 'transcript.inline.mark': f'bg:{bg} {bg}', 'transcript.inline.tick': f'bg:{code_bg} {code_bg}',   # ** and ` keep their cells (selection maps 1:1) but are not drawn
                               
                                'transcript.strong': f'{text} bold',
                                'transcript.user.label': f'bg:{user_band} {accent}', 'transcript.user': f'bg:{user_band} {text}',
                                'diff.add': green if light else '#7ee0a4' if theme != 'matrix' else f'{text} bold',
                                'diff.del': red if light else '#ff8f8f' if theme != 'grey' else readable_dim,
                                'diff.head': f'{accent}',
                                'plan.header': f'{accent} bold', 'plan.done': toward(bg, role['ok'], 0.6), 'plan.current': f'{text}',
                                'plan.pending': readable_dim,
                                'status.sep': border, 'status.warn': f'{accent}', 'status.strong': f'{text}',
                                'transcript.rail.user': accent, 'transcript.rail.agent': border,
                                'transcript.rail.agent.head': f'{accent}',
                                'transcript.rail.card': accent, 'transcript.note': readable_dim,
                                'transcript.system.mark': accent, 'transcript.system': readable_dim,
                                'topbar': f'bg:{bar_bg} {readable_dim}', 'topbar.brand': f'bg:{bar_bg} {accent}', 'topbar.text': f'bg:{bar_bg} {text}',
                                'topbar.project': f'bg:{bar_bg} {text} bold', 'topbar.dim': f'bg:{bar_bg} {readable_dim}',
                                'topbar.live': f'bg:{bar_bg} {accent}', 'topbar.warn': f'bg:{accent} {bg}',
                                'topbar.chip': f'bg:{bar_bg} {accent}',
                                'meter.ok': f'bg:{bar_bg} {text}', 'meter.warm': f'bg:{bar_bg} {warm}',
                                'meter.hot': f'bg:{bar_bg} {hot}', 'meter.text': f'bg:{bar_bg} {readable_dim}',
                                'meter.empty': f'bg:{bar_bg} {blend("background", "text", 0.3)}',
                                'meter.zone': f'bg:{bar_bg} ' + '#' + ''.join(f'{(int(warm[i:i + 2], 16) + int(bar_bg[i:i + 2], 16)) // 2:02x}' for i in (1, 3, 5)),
                                'transcript.heading': f'{accent} bold', 'transcript.heading.mark': f'{bg}',   # «## » keeps its cells, unseen
                                'transcript.bullet': f'{role["action"]}', 'transcript.table': border,
                                'transcript.quote.mark': f'{accent}', 'transcript.quote': f'{readable_dim} italic',
                                'transcript.hint.label': f'{readable_dim} italic', 'transcript.hint.key': role['info'],
                                'transcript.hint': readable_dim, 'transcript.hint.sep': border,
                                'transcript.note.title': f'{text}', 'transcript.note.subtitle': f'{text}',
                                'transcript.agent.label': f'{readable_dim}',
                                'transcript.tool.mark': border, 'transcript.tool': readable_dim,
                                'transcript.tool.verb': role['action'], 'transcript.tool.sep': border,
                                # 3.12 (a friend: «результат с галочкой… бледный дымный зелёный»): a done step's ✓ is a pale,
                                # smoky green — the theme's quiet colour drawn towards green, calm next to the answer
                                'transcript.tool.ok': green if light else f'{text} bold' if theme == 'matrix' else toward(readable_dim, role['ok'], 0.62),
                                'transcript.tool.fail': red if light else '#ff8f8f',
                                'think.button': f'bg:{toward(bg, role["action"], 0.28)} {text}', 'think.hint': readable_dim,
                                'think.rail': border, 'think.text': f'{readable_dim} italic',
                                'button.focused button.text': f'bg:{accent} {bg} bold',
                                'button.focused button.arrow': f'bg:{accent} {bg} bold',
                                'transcript.step.run': f'{accent}', 'transcript.step.verb': role['action'],
                                'transcript.step.target': text, 'transcript.step.target.run': f'{text}',
                                'transcript.step.path': role['info'], 'transcript.step.cmd': role['shell'],
                                'transcript.step.query': role['ask'], 'transcript.step.clean': toward(bg, role['ok'], 0.6),
                                'transcript.step.warn': role['ask'],
                                'diff.panel.edge': f'bg:{panel} {border}', 'diff.panel.num': f'bg:{panel} {border}',
                                'diff.panel.ctx': f'bg:{panel} {readable_dim}', 'diff.panel.ctx.mark': f'bg:{panel} {readable_dim}',
                                'diff.panel.add': f'bg:{panel_add} {green}', 'diff.panel.add.mark': f'bg:{panel_add} {green}',
                                'diff.panel.del': f'bg:{panel_del} {red}', 'diff.panel.del.mark': f'bg:{panel_del} {red}',
                                'transcript.card': f'{accent}', 'transcript.label': f'{readable_dim}',
                                'transcript.fence': f'bg:{code_bg} {border}', 'transcript.fence.lang': f'bg:{code_bg} {readable_dim} italic',
                                'transcript.code': f'bg:{code_bg} {text}',
                                'transcript.code.kw': f'bg:{code_bg} ' + ('#7c3aed' if light else '#c792ea' if theme != 'matrix' else f'{text} bold'),
                                'transcript.code.str': f'bg:{code_bg} ' + ('#2f6f1f' if light else '#c3e88d' if theme != 'matrix' else text),
                                'transcript.code.com': f'bg:{code_bg} {readable_dim} italic',
                                'transcript.code.num': f'bg:{code_bg} ' + ('#b5481b' if light else '#f78c6c' if theme != 'matrix' else text),
                                'transcript.code.fn': f'bg:{code_bg} ' + ('#1d4ed8' if light else '#82aaff' if theme != 'matrix' else f'{text} bold'),
                                'transcript.code.bi': f'bg:{code_bg} ' + ('#8a5300' if light else '#ffcb6b' if theme != 'matrix' else text),
                                'transcript.table.head': f'{text} bold',
                                'strip': f'bg:{bg} {readable_dim}', 'strip.sep': f'bg:{bg} {border}', 'strip.warn': f'bg:{bg} {accent}',
                                'strip.live': f'bg:{bg} {accent}', 'strip.button': f'bg:{bg} {readable_dim}',
                                'strip.done': f'bg:{bg} {accent}', 'selected': f'noreverse bg:{blend("background", "accent", 0.45)} #ffffff',
                                'work.header': f'{accent} bold', 'work.right': readable_dim, 'work.done': readable_dim, 'work.fail': f'{accent}',
                                'work.live': f'{text}', 'footer.add': role['ok'], 'footer.del': role['bad'], 'footer.key': role['info'],
                                'mode.default': f'bg:{blend("background", "text", 0.22)} {text}',
                                'segment.on': f'bg:{accent} {bg} bold', 'segment.off': f'{readable_dim}',
                                'footer.words': f'{readable_dim}',
                                'approval.card': f'{text}', 'approval.card frame.border': f'{warm}', 'approval.title': f'bg:{warm} {bg} bold',
                                'approval.target': f'{text} bold',
                                'mode.yolo': f'bg:{warm} {bg} bold', 'mode.plus': f'bg:{hot} #ffffff bold',
                                'mode.plan': f'bg:{calm} #0b1a26 bold', 'mode.hint': f'{readable_dim} italic',
                                'mode.default.edge': f'bg:{bg} {blend("background", "text", 0.22)}',
                                'mode.yolo.edge': f'bg:{bg} {warm}', 'mode.plus.edge': f'bg:{bg} {hot}',
                                'mode.plan.edge': f'bg:{bg} {calm}',
                                'footer.effort': readable_dim,
                                'shadow': 'bg:' + shade, 'dialog shadow': 'bg:' + shade,     # not prompt_toolkit's navy
                                'host': f'bg:{bar_bg} {readable_dim}', 'host.ask': f'bg:{accent} {bg} bold'}
        from .agents_ui import styles as agent_styles
        rules.update(agent_styles(text, readable_dim, accent, bg, blend, role['ok'], role['bad'], dlg_bg, dlg_text))
        from .typeface import styled
        rules['thought.italic'] = 'italic'           # the agent's own thoughts in the thoughts panel
        rules['rage.pill'] = 'bg:#b3261e #ffffff bold'   # /rage, /ragegoal in the footer
        rules['extreme.pill'] = 'bg:#5b2bd8 #ffffff bold'   # /extreme, next to it
        rules['secure.pill'] = 'bg:#1f7a4d #ffffff bold'    # /secure
        return Style.from_dict(_regular_on_fill(styled(rules), bg))

    def editor_height(self):
        """The input grows with what is typed — wrapped rows count, not only Enter — up to half the window (3.12: a
        long prompt stayed in two rows and scrolled inside them); the conversation keeps at least 12 rows."""
        rows = self.app.output.get_size().rows if hasattr(self, 'app') else 24
        cap = 3 if rows < 22 else max(5, min(rows // 2, rows - 14))
        visual = self._editor_rows(cap) if hasattr(self, 'editor') else 1
        return min(cap, max(1, rows - 9), max(2, visual))

    def _editor_overflows(self):
        """The typed text takes more rows than the input shows: the scrollbar appears."""
        info = getattr(self.editor.window, 'render_info', None)
        if info is None:
            return False
        return info.content_height > info.window_height

    def editor_dimension(self):
        """A range, not a fixed size: with the work panel, lanes or a card open the layout gives the input less
        instead of failing as a whole («Window too small», 3.12)."""
        from prompt_toolkit.layout.dimension import Dimension
        wanted = self.editor_height()
        return Dimension(min=min(wanted, 2), max=wanted, preferred=wanted)

    def _editor_rows(self, limit=None):
        """Rows the typed text takes at the input's width, wrapped between words as it is drawn (word_wrap.plan).
        The layout asks this on every key and every frame: lines are measured once each (a long draft used to be
        wrapped whole on every keystroke — the window lagged behind typing), and counting stops at `limit`, the
        most the input ever shows."""
        text = self.editor.text
        info = getattr(self.editor.window, 'render_info', None)
        if info is not None and info.window_width:
            width = info.window_width - 2                                    # the «› » prompt
        else:
            columns = self.app.output.get_size().columns if hasattr(self, 'app') else 80
            width = columns - 6                                              # frame, padding, prompt
        width = max(10, width)
        cached = getattr(self, '_editor_rows_cache', None)
        if cached is not None and cached[0] == text and cached[1] == width and cached[2] == limit:
            return cached[3]
        lines = getattr(self, '_editor_line_rows', None)
        if lines is None or lines[0] != width or len(lines[1]) > 512:
            lines = self._editor_line_rows = (width, {})
        known = lines[1]
        from prompt_toolkit.utils import get_cwidth
        from .word_wrap import hang, plan
        count = 0
        for line in text.split('\n'):
            if limit is not None and count >= limit:
                break
            if len(line) <= width // 2:                                      # short: one row, no need to measure
                count += 1
                continue
            if limit is not None and len(line) >= width * (limit - count):  # every mark takes a cell at least
                count = limit
                break
            rows = known.get(line)
            if rows is None:
                chars = list(line)
                rows = known[line] = 1 + len(plan(chars, [get_cwidth(char) for char in chars], width, hang(line)))
            count += rows
        self._editor_rows_cache = (text, width, limit, count)
        return count

    def active_children(self):
        # UI-local receipt membership, not mode availability or generic busy state.
        # Old completed/failed receipts stay in history but cannot reopen this turn.
        if not self.state.busy:
            return []
        active = {'created', 'running', 'provider_start', 'tool_intent', 'tool_result'}
        return [(identifier, child) for identifier, child in self.state.children.items()
                if identifier in self.state.turn_children and child['phase'] in active]

    def _lanes_shown(self):
        from .ultra_lanes import lane_rows
        return self.state.busy and bool(lane_rows(self))

    def orchestration_active(self):
        # The office lanes in the work panel already name every executor: no second roster below them.
        return bool(self.active_children()) and not self._lanes_shown()

    def activity_height(self):
        if not self.orchestration_active():
            return 0
        count = len(self.active_children())
        return 2 + min(3, count) if count else 0

    def orchestration_header(self):
        children = self.active_children()
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        return fit('│ Оркестрация · ' + str(len(children)) + (' агент' if len(children) == 1 else ' агента' if len(children) < 5 else ' агентов') + ' в работе · /routes — подробно', max(1, width - 3)).rstrip()

    def active_summary(self):
        children = self.active_children()
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        label = 'Оркестрация'
        tasks = '; '.join(identifier[:8] + ': ' + child['goal'] for identifier, child in children[:2])
        return fit(label + ' · ' + str(len(children)) + ' активны · ' + tasks, max(1, width - 1)).rstrip()

    def active_roster(self):
        children = self.active_children()
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        rows = []
        for identifier, child in children[:3]:
            who = (child.get('who') + ' ' if child.get('who') else '') + identifier[:8]
            rows.append(fit('● ' + who + ' · ' + self.phase_label(child['phase']) + ' · ' + child['goal'], max(1, width - 3)).rstrip())
        if len(children) > 3:
            rows[-1] = fit(rows[-1], max(1, width - 22)).rstrip() + ' · ещё ' + str(len(children) - 3)
        return '\n'.join(rows)

    def status_height(self):
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        rows = self.app.output.get_size().rows if hasattr(self, 'app') else 24
        return min(max(1, rows - 10 - bool(self.active_children())), len(self.wrapped_status_text().splitlines()))

    def wrapped_status_text(self):
        import textwrap
        width = max(1, self.app.output.get_size().columns - 1)
        return textwrap.fill(self.status_text(), width=width, break_long_words=True, break_on_hyphens=False)

    def compact_status_text(self):
        # Presentation only: full, authoritative details remain in /status.
        from .status_view import compact_parts
        attachment = getattr(self, 'pending_file_attachment', None)
        text = (('⚠ Нужен разбор: /recover · ' if getattr(self, 'recovery_pending', False) and not self.state.busy else '')
                + (('Файл RAM · ' + attachment.relative + ':' + str(attachment.start) + '-' + str(attachment.end) + ' · @+Tab · ') if attachment is not None else '')
                + (getattr(self, 'draft_status', '') + ' · ' if getattr(self, 'draft_status', '') not in ('',) + QUIET_DRAFT
                   and not (self.state.busy and 'ожидает подтверждённого' in getattr(self, 'draft_status', '')) else '')
                + ('Claude experimental · LIVE OFF · без fallback' if getattr(self, 'claude_selected', False) else clean(' · '.join(self._narrow_parts())))
                + (' · Контекст ждёт задачи' if self.pending_import is not None else ''))
        for old, new in (
            ('Рабочая копия, без autoapply в оригинал', 'Копия: без autoapply'),
            ('Office: resume после проверок', 'Office: resume с проверкой'),
            ('Интеграция недоступна: ACL/xattrs', 'Нет интеграции: ACL/xattrs'),
            ('авто со следующей задачи', 'авто: следующая задача'),
            ('разрешено путей:', 'путей:'),
            ('команды с подтверждением', 'команды: спросить'),
        ):
            text = text.replace(old, new)
        import textwrap
        width = max(1, self.app.output.get_size().columns - 1)
        return textwrap.fill(text, width=width, break_long_words=True, break_on_hyphens=False)

    def _narrow_parts(self):
        """The narrow layout's status in the words of the wide one: the mode pill's name, no internal labels."""
        from .status_view import compact_parts
        from .permission_ui import badge
        laddered = badge(self)
        parts = []
        for part in compact_parts(self.ui):
            if part in self.SOURCE_NAMES:
                part = self.SOURCE_NAMES[part]          # «Legacy · unclassified» stays in /status only
            elif laddered is not None and part.split(' · ', 1)[0] == 'DEFAULT':
                part = laddered[0] + part[len('DEFAULT'):]
            if part:
                parts.append(part)
        return parts

    def minimum_compact_rows(self):
        return 5 + self.editor_height() + bool(self.active_children()) + self.compact_status_height() + self.compact_hint_height()

    def compact_status_height(self):
        return len(self.compact_status_text().splitlines())

    def compact_key_hints(self):
        # The keys are a «hint:» line of the dialogue (hints_ui.py); a narrow window keeps only the way out.
        width = self.app.output.get_size().columns
        return 'Ctrl-Q выход · /help' if width >= 30 else 'Ctrl-Q'

    def compact_hint_height(self):
        return len(self.compact_key_hints().splitlines())

    def _host_bar(self):
        ""
        path = os.environ.get('HOST_BAR_FILE')
        if not path:
            return '', False
        try:
            stat = os.stat(path)
            cached = getattr(self, '_host_cache', None)
            if cached is None or cached[0] != stat.st_mtime_ns:
                with open(path, encoding='utf-8') as handle:
                    data = json.loads(handle.read(4096))
                text = clean(str(data.get('text', '')))[:400] if isinstance(data, dict) else ''
                self._host_cache = (stat.st_mtime_ns, text, bool(isinstance(data, dict) and data.get('ask') is True))
            _, text, asking = self._host_cache
            if time.time() - stat.st_mtime > 15:
                return 'HOST · данные строки устарели', False
            return text, asking
        except (OSError, ValueError):
            return '', False

    def host_line(self):
        text, asking = self._host_bar()
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        prefix = ' HOST ⚠ ' if asking else ' HOST · '
        body = text[len('HOST'):].lstrip(' │·') if text.startswith('HOST') else text
        return fit(prefix + body, max(1, width - 1)).rstrip()

    @staticmethod
    def phase_label(phase):
        return {'created': 'создан', 'running': 'работает', 'provider_start': 'модель',
                'completed': 'завершён', 'failed': 'ошибка', 'cancelled': 'остановлен',
                'limited': 'лимит шагов', 'interrupted': 'прерван', 'tool_intent': 'инструмент',
                'tool_result': 'результат инструмента', 'assistant': 'ответ'}.get(phase, phase)

    @staticmethod
    def verification_label(status):
        from .terminal_ui import VERIFICATION_LABELS
        return VERIFICATION_LABELS.get(status, VERIFICATION_LABELS['unknown'])

    def roster(self):
        rows = ([self.ui.verification_badge()] if self.ui.verifications else []) + ['main · ' + self.ui.phase]
        if not self.state.children:
            rows += ['Дочерние агенты в этом запуске', 'пока не наблюдались.']
        for identifier, child in list(self.state.children.items())[-4:]:
            rows += [identifier[:8] + ' · ' + self.phase_label(child['phase']),
                     '  ' + fit(child['goal'], 30).rstrip() + ' · Проверка: ' + self.verification_label(child.get('verification', 'not_configured'))]
        if len(self.state.children) > 4:
            rows.append('Ещё наблюдено: ' + str(len(self.state.children) - 4))
        return '\n'.join(rows)

    def compact_roster(self):
        count = len(self.state.children)
        completed = sum(child['phase'] == 'completed' for child in self.state.children.values())
        latest = self.state.workflow[-1] if self.state.workflow else 'Событий пока нет.'
        return (self.ui.verification_badge() or 'main · ' + self.ui.phase) + f'\nИсполнители: {count} наблюдено · {completed} завершены\n' + latest

    def _set_plan(self, arguments):
        steps = arguments.get('steps') if isinstance(arguments, dict) else None
        plan = []
        for step in steps if isinstance(steps, list) else []:
            if isinstance(step, dict) and isinstance(step.get('text'), str) and step.get('status') in ('pending', 'in_progress', 'done'):
                plan.append((step['status'], ' '.join(clean(step['text']).split())[:200]))
        self.plan = plan[:20]

    def plan_visible(self):
        plan = getattr(self, 'plan', None)
        return bool(plan) and (self.state.busy or any(status != 'done' for status, _ in plan))

    def plan_height(self):
        return 1 if self.plan_visible() else 0

    def plan_fragments(self):
        """The plan on one row: «План 1/3  ✓ прочитать · ◐ исправить · ○ проверить»; when it does not fit,
        from the step before the current one, with «✓ 2 ·» for the done steps left out and «· +N» for the rest."""
        plan = getattr(self, 'plan', None) or []
        width = (self.app.output.get_size().columns if hasattr(self, 'app') else 80) - 2
        done = sum(status == 'done' for status, _ in plan)
        head = ' План ' + str(done) + '/' + str(len(plan)) + '  '
        current = next((index for index, (status, _) in enumerate(plan) if status != 'done'), len(plan) - 1)
        marks = {'done': ('class:plan.done', '✓ '), 'in_progress': ('class:plan.current', '◐ '), 'pending': ('class:plan.pending', '○ ')}

        def row(start):
            parts = [('class:plan.header', head)] + ([('class:plan.done', '✓ ' + str(start)), ('class:status.sep', ' · ')] if start else [])
            used = sum(cells(text) for _, text in parts)
            for index in range(start, len(plan)):
                status, text = plan[index]
                style, mark = marks[status]
                piece = mark + text
                rest = len(plan) - index - 1
                reserve = cells(' · +' + str(rest)) if rest else 0
                sep = 3 if index > start else 0
                if used + sep + cells(piece) + reserve > width:
                    if index == start:
                        parts.append((style, fit(piece, max(4, width - used - reserve)).rstrip()))
                        index += 1
                    if index < len(plan):
                        parts.append(('class:plan.pending', ' · +' + str(len(plan) - index)))
                    return parts, False
                if sep:
                    parts.append(('class:status.sep', ' · '))
                parts.append((style, piece))
                used += sep + cells(piece)
            return parts, True
        whole, fits = row(0)
        return whole if fits or current <= 1 else row(max(0, current - 1))[0]

    def activity_label(self):
        """What the turn is doing right now, from observed events only."""
        if not self.state.busy:
            return ''
        started = getattr(self, '_turn_started', None)
        seconds = int(time.monotonic() - started) if started else 0
        from .theme_fx import enabled as motion
        spinner = '◐◓◑◒'[int((time.monotonic() - started) * 4) % 4 if started and motion() else seconds % 4]
        if getattr(self, '_compacting_since', None):
            return spinner + ' сжимаю историю… · ' + str(seconds) + ' с'
        tool = getattr(self, '_activity_tool', '')
        if tool:
            return spinner + ' ' + tool + ' · ' + str(seconds) + ' с'
        if self.state.streamed:
            return spinner + ' отвечает · ' + str(seconds) + ' с'
        return spinner + ' думает · ' + str(seconds) + ' с'

    def composer_title(self):
        label = self.activity_label()
        return (label + ' · Ctrl-C — остановить ') if label else ''

    def _context_label(self):
        """'контекст 12% · ' from the endpoint's own token count; '' until it has reported one."""
        probe = getattr(self.agent, 'context_meter', None) if self.agent is not None else None
        try:
            meter = probe() if callable(probe) else None
        except Exception:  # noqa: BLE001
            return ''
        if not isinstance(meter, dict):
            return ''
        tokens, window = meter.get('prompt_tokens'), meter.get('window')
        if type(tokens) is not int or type(window) is not int or window <= 0:
            return ''
        return 'контекст ' + str(min(999, round(100 * tokens / window))) + '% · '

    def topbar(self):
        """Brand tab, project and model; the live state on the right. Secondary details sit on the line below."""
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        project = os.path.basename(self.project.rstrip('/')) or self.project
        brand = self._brand()
        if getattr(self, 'claude_selected', False):
            middle, model = 'Claude experimental · LIVE OFF', 'Нет fallback · /claude'
        else:
            middle = ('OFFLINE · ' if self.offline_fixture else '') + project
            model = ('сценарная модель · ' if self.offline_fixture else '') + self.model
        if self.state.busy:
            label = self.activity_label()
            state = ('◐ выполняется' + (' · ' + label.split(' · ')[-1] if width >= 100 and label else '')) if label else '◐ выполняется'
        elif getattr(self, 'recovery_pending', False):
            state = '⚠ нужен разбор: /recover'
        else:
            state = self.idle_state()
        right = ' ' + state + ' '
        chip = self.thoughts_ui.chip() if hasattr(self, 'thoughts_ui') and width >= 60 else []     # «Мысли», after the model
        if width >= 70 and not getattr(self, 'claude_selected', False):
            from .model_state_ui import chip as state_chip
            chip = state_chip(self) + chip                                                           # ◉ the model's state
        if width >= 90:
            from . import expand_ui
            chip = chip + expand_ui.chip(self)                                                       # «Развернуть»: thoughts, steps, diffs
        chip_cells = sum(cells(fragment[1]) for fragment in chip)
        room = max(0, width - cells(brand) - cells(right) - chip_cells - 1)
        # The meter takes what the whole model name leaves; when that is too little, a shorter form, and only
        # past that the model name is shortened (to no less than ~16 cells).
        meter = self._meter(room - cells(' ' + middle + ' · ' + model) - 2) or self._meter(room - cells(' ' + middle) - 18)
        meter_cells = sum(cells(fragment[1]) for fragment in meter)
        left = fit(' ' + middle + ' · ' + model, room - meter_cells - (2 if meter else 0)).rstrip()
        split = min(len(left), len(' ' + middle))
        if meter:
            meter = [('class:topbar', '  ')] + meter
            meter_cells += 2
        state_style = 'class:topbar.warn' if state.startswith('⚠') else ('class:topbar.live' if self.state.busy else 'class:topbar.dim')
        from .theme_fx import brand as fx_brand
        brand_fragments = fx_brand(getattr(self.ui, 'shown_theme', ''), brand) or [('class:topbar.brand', brand)]
        return brand_fragments + [('class:topbar.project', left[:split]), ('class:topbar.dim', left[split:], self._model_click)] + meter + chip + [
                ('class:topbar', ' ' * max(0, width - cells(brand) - cells(left) - meter_cells - chip_cells - cells(right))), (state_style, right)]

    def _meter(self, room):
        """Context fill after the model: `▰▰▱▱▱▱▱▱ 37k/131k · 28%`; a click chooses the window (window_ui.open_picker)."""
        if getattr(self, 'claude_selected', False) or self.agent is None:
            return []
        from .context_meter import fragments, reading
        from .model_router import route_badge
        badge = route_badge(self)          # «⚡ быстрая» / «◆ сильная» for a few seconds after the turn starts
        room -= sum(cells(fragment[1]) for fragment in badge)

        def click(mouse_event):
            from prompt_toolkit.mouse_events import MouseEventType
            if mouse_event.event_type != MouseEventType.MOUSE_UP:
                return NotImplemented
            from .window_ui import open_picker
            open_picker(self)              # 64k / 128k / 256k / 512k / 1M or as the model has; /compact from there
            return None
        meter = fragments(reading(self.agent), max(0, room), click)
        return badge + meter if meter or badge else []

    def _model_click(self, mouse_event):
        """A click on the model name in the top bar opens the model window."""
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type != MouseEventType.MOUSE_UP:
            return NotImplemented
        if self.picker is None and self.pending is None and not getattr(self, 'claude_selected', False):
            self.open_model_picker()
        return None

    def heading(self):
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        project = os.path.basename(self.project.rstrip('/')) or self.project
        if getattr(self, 'claude_selected', False):
            first, second = 'Claude experimental · LIVE OFF', 'Нет fallback · /claude'
        else:
            first = ('OFFLINE · ' if self.offline_fixture else '') + ('выполняется · ' if self.state.busy else '') + project
            second = ('сценарная модель · ' if self.offline_fixture else '') + self.model
        # A portable terminal cannot resize one font. Two rows of block glyphs
        # enlarge the wordmark without terminal escape tricks or global settings.
        if width >= 80:
            rows = ('▛ █ █ █▀▄ ▀ ▄▀▀ ▄▀▄ █▀▄ ▄█▄ ▜',
                    '▙ █▄█ █ █ █ ▀▄▄ ▀▄▀ █   ▀▄▄ ▟')
            colors = ('#ff6fb5', '#ffa668', '#f4dc70', '#7ee0a4', '#76c2ff', '#c096ff')
            fragments = []
            for line, detail in zip(rows, ('[unicore] · ' + first, second)):
                if fragments:
                    fragments.append(('', '\n'))
                fragments.append(('', ' '))
                fragments.extend((colors[index % len(colors)] + ' bold' if self.ui.theme == 'unicore' else 'class:header', char)
                                 for index, char in enumerate(line))
                fragments.append(('class:hint', '   ' + fit(detail, max(1, width - cells(line) - 5)).rstrip()))
            return fragments
        return [('class:header', ' [unicore]'),
                ('class:hint', '  ' + fit(first, max(1, width - 15)).rstrip() + '\n ' + fit(second, max(1, width - 2)).rstrip())]

    def _dispatch(self, callback):
        if self.loop is not None and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(callback)
            except RuntimeError:
                pass  # loop closed during shutdown; no UI remains to mutate

    def off_loop(self):
        """True on a worker thread while the interface runs: widget changes must go through the loop."""
        owner = getattr(self, '_loop_thread', None)
        return (owner is not None and threading.get_ident() != owner and self.loop is not None
                and not self.loop.is_closed() and not self.state.closing)

    def _read_for_numbers(self, path):
        """The edited file as it is now (for the line numbers of the change panel); None if it cannot be read."""
        if not isinstance(path, str) or not path:
            return None
        try:
            full = os.path.join(self.project, path) if not os.path.isabs(path) else path
            if os.path.getsize(full) > 2_000_000:
                return None
            with open(full, encoding='utf-8', errors='replace') as handle:
                return handle.read()
        except (OSError, ValueError):
            return None

    def notice(self, text):
        if self.off_loop():
            self._dispatch(lambda: self.notice(text)); return
        if self.state.busy and getattr(self, '_answer_open', False):
            if str(text).startswith(('  ▸ ', '  ✓ ', '  ✗ ')):
                self.state.append('\n' + text + '\n')     # a step of the running answer (e.g. compaction)
            else:
                # Never inside a sentence being streamed: shown at once as a toast, written after the answer.
                self.__dict__.setdefault('_deferred_notices', []).append(text)
                self._toast(' '.join(clean(str(text)).split())[:90], 4)
                return
        else:
            self.state.gap(1)
            self.state.append(clean(text).lstrip('\n') + '\n', note=True)
        self._refresh_transcript()

    def event(self, kind, payload):
        # Copy metadata now, not a mutable tool argument reference.
        data = dict(payload)
        if kind in ('tool_intent', 'tool_result') and not data.get('session_id'):
            # Synchronously in the worker thread: tool_intent arrives before the tool runs, so the
            # previous file text can still be read for /undo.
            try:
                log = self._undo_log()
                if log is not None:
                    if kind == 'tool_intent':
                        log.before(data.get('id'), data.get('name'), data.get('arguments'))
                    else:
                        log.after(data.get('id'), data.get('result'))
            except Exception:  # noqa: BLE001 - undo bookkeeping must never disturb the turn
                pass
        self._dispatch(lambda: self._event(kind, data))

    def _undo_log(self):
        log = getattr(self, 'undo', None)
        if log is None or getattr(log, 'session_id', None) != self.session_id:
            core = self._core_tools()
            if core is None:
                return None
            from .undo import UndoLog
            path = None
            store = getattr(self.agent, 'store', None)
            if store is not None and getattr(store, 'path', None) is not None and self.session_id:
                path = os.path.join(str(store.path.parent), 'undo', self.session_id + '.json')
            log = self.undo = UndoLog(core, path)
            log.session_id = self.session_id
        return log

    def _message_count(self):
        """How many messages the session holds now: the index the next request starts at (at least 1: the
        system message comes first)."""
        store = getattr(self.agent, 'store', None)
        try:
            with store._lock:
                count = store._db.execute('SELECT count(*) FROM v2_messages WHERE session_id=?', (self.session_id,)).fetchone()[0]
            return max(1, int(count))
        except Exception:  # noqa: BLE001
            return None

    def open_undo(self):
        log = getattr(self, 'undo', None)
        paths = log.paths() if log is not None else []
        if self.state.busy:
            self.notice('/undo доступен после завершения текущей задачи.')
            return
        if not paths:
            self.notice('Отменять нечего: в этом запуске агент не менял файлы (или они уже возвращены). '
                        'Команды и работа исполнителей не отменяются.')
            return
        from prompt_toolkit.widgets import TextArea
        listing = '\n'.join('  ' + clean(path)[:160] for path in paths[:30]) + ('\n  …' if len(paths) > 30 else '')
        body = TextArea(text='Вернуть файлы к состоянию до последнего хода агента:\n' + listing +
                        '\n\nФайл возвращается, только если в нём сейчас ровно то, что записал агент. '
                        'Созданные агентом файлы удаляются. Запущенные команды не отменяются.',
                        read_only=True, focusable=False, wrap_lines=True, height=min(14, 6 + len(paths)))
        cancel = button('Отмена', handler=self.close_theme_picker)
        self.picker_kind = 'undo'
        self.picker = dialog(title='Отмена правок агента', body=body, preferred_width=84,
                             buttons=[cancel, button('Вернуть файлы', handler=self.apply_undo)], with_background=False)
        self._picker_floats = self.picker
        self.app.layout.focus(cancel)
        self.app.invalidate()

    def apply_undo(self):
        log = getattr(self, 'undo', None)
        self.close_theme_picker()
        if log is None or self.state.busy:
            return
        restored, skipped = log.undo_last()
        if restored and self._memory() is not None:
            self._memory().record('undo', paths=', '.join(restored)[:200])
        lines = []
        if restored:
            lines.append('Возвращено: ' + ', '.join(clean(path)[:120] for path in restored) + '.')
            # The model's history still says the edits exist: tell it with the next message.
            self._undo_note = ('[Note from the interface: the user undid your file changes from the previous turn. '
                               'These files are back to their earlier state: ' + ', '.join(restored)[:2000] + '. '
                               'Re-read them before relying on their content.]')
        for path, reason in skipped:
            lines.append('Не тронут ' + clean(path)[:120] + ': ' + reason + '.')
        self.notice('\n'.join(lines) or 'Отменять нечего.')

    def apply_redo(self):
        """/redo: the edits /undo took back last come back (as in OpenCode)."""
        log = getattr(self, 'undo', None)
        if self.state.busy:
            self.notice('/redo доступен после завершения текущей задачи.')
            return
        if log is None or not log.undone:
            self.notice('Возвращать нечего: /redo повторяет то, что отменил /undo в этом запуске, пока агент не правил дальше.')
            return
        restored, skipped = log.redo_last()
        lines = []
        if restored:
            lines.append('Правки снова на месте: ' + ', '.join(clean(path)[:120] for path in restored) + '.')
            self._undo_note = ('[Note from the interface: the user redid your file changes that were undone. These files '
                               'hold your edits again: ' + ', '.join(restored)[:2000] + '. Re-read them before relying on '
                               'their content.]')
        for path, reason in skipped:
            lines.append('Не тронут ' + clean(path)[:120] + ': ' + reason + '.')
        self.notice('\n'.join(lines) or 'Возвращать нечего.')

    def _bold(self):
        bold = self.__dict__.get('_bold_filter')
        if bold is None:
            from .transcript_style import BoldFilter
            bold = self._bold_filter = BoldFilter()
        return bold

    def _live_thoughts(self):
        thoughts = self.__dict__.get('_thoughts')
        if thoughts is None:
            from .live_thoughts import LiveThoughts
            thoughts = self._thoughts = LiveThoughts(self.state)
        return thoughts

    def _thought_event(self, payload):
        """A piece of the model's reasoning: under the «Думаю» button of the running answer."""
        if payload.get('session_id') or not self.state.busy:
            return
        self._writing = False
        if self._live_thoughts().add(str(payload.get('text', ''))):
            self._refresh_transcript()

    def _thoughts_done(self):
        thoughts = self.__dict__.get('_thoughts')
        if thoughts is not None and thoughts.finish():
            self._refresh_transcript()

    def toggle_thoughts(self, number=None):
        """Open or close the thoughts: the block whose button is on dialogue line `number`, else the newest."""
        if self.off_loop():
            self._dispatch(lambda: self.toggle_thoughts(number)); return False
        thoughts = self._live_thoughts()
        if number is None:
            changed = thoughts.toggle()
            if not changed:
                self._toast('Мысли модели: ' + ('буду показывать сразу' if thoughts.open else 'под кнопкой «Думаю»')
                            + ' · эта модель их пока не присылала', 4)
        else:
            lines = self.dialogue.buffer.document.lines
            if '\n'.join(lines) != self.state.transcript:
                return False
            found = thoughts.block_at(lines, number, self.state.ui_lines())
            if found is None:
                return False
            changed = thoughts.toggle(found[0], at=self.state.line_offset(number))
        if changed:
            self._refresh_transcript()
        if hasattr(self, 'app'):
            self.app.invalidate()
        return changed

    def _menu_query(self):
        """The typed «/…» while the command menu is open, else None."""
        buffer = self.editor.buffer
        state = buffer.complete_state
        if state is None:
            return None
        # what was typed, not the suggestion Tab put in the line («/se», not «/settings»)
        text = state.original_document.text_before_cursor.lstrip()
        if not state.completions or not text.startswith('/') or ' ' in text:
            return None
        return text

    def _menu_head(self):
        query = self._menu_query()
        if query is None:
            return []
        from .commands import COMMANDS
        shown = len(self.editor.buffer.complete_state.completions)
        total = len(COMMANDS) + len(self._custom_menu())
        if query == '/':
            return [('class:menu.head', ' Все команды · %d · частые сверху · начните печатать имя ' % total)]
        return [('class:menu.head', ' Команды на «'), ('class:menu.head.query', query), ('class:menu.head', '» · %d из %d ' % (shown, total))]

    def toggle_live(self, number):
        """A click on the running command: its first line sends it to the background, its output unfolds."""
        from .live_steps import live_click
        try:
            return live_click(self, number)
        except Exception:  # noqa: BLE001 - display only
            return False

    def toggle_steps(self, number):
        """A click on «▸ развернуть» of folded small steps (live_steps.py)."""
        from .live_steps import toggle
        return toggle(self, number)

    def toggle_diff(self, number):
        """A click on the last line of a change panel: «▸ ещё N строк» unfolds it, «▴ свернуть» folds it back."""
        from .transcript_style import DIFF, DIFF_LESS, DIFF_MORE
        lines = self.dialogue.buffer.document.lines
        if '\n'.join(lines) != self.state.transcript or not 0 <= number < len(lines) or number not in self.state.ui_lines():
            return False
        line = lines[number]
        if not line.startswith(DIFF) or not (DIFF_MORE in line or DIFF_LESS in line):
            return False
        at = self.state.line_offset(number)
        for panel in reversed(self.__dict__.get('_diff_panels', [])):
            old, new = (panel['short'], panel['full']) if DIFF_MORE in line else (panel['full'], panel['short'])
            start = at + len(line) + 1 - len(old)              # the clicked line is the panel's last one
            if start >= 0 and self.state.transcript.startswith(old, start):
                self.state.replace_last(old, new, ui=True, at=start)
                self._refresh_transcript()
                return True
        return False

    def _think_split(self):
        split = self.__dict__.get('_think_filter')
        if split is None:
            from .live_thoughts import ThinkFilter
            split = self._think_filter = ThinkFilter()
        return split

    def _answer_text(self, piece):
        self._thoughts_done()
        self._writing = True
        self._activity_tool = ''
        if getattr(self, '_after_tool', False):
            self._after_tool = False
            self.state.append(self._bold().flush() + '\n')
        self.state.append(self._bold().feed(piece))

    def _event(self, kind, payload):
        if kind == 'thought':
            return self._thought_event(payload)
        if kind == 'user.steer.shown':
            # A queued ▸ message reached the agent between its steps: it shows up in the dialogue right there.
            self._thoughts_done()
            text = str(payload.get('text', ''))
            self.state.append(('\n' if not self.state.transcript.endswith('\n') else '') + '\nВы › '
                              + _shown_message(text).replace('\n', '\n     ') + '\n\n[unicore] › ')
            self._follow = True
            return None
        if kind in ('provider_start', 'tool_intent', 'completed', 'failed', 'cancelled', 'limited') and not payload.get('session_id'):
            held = self.__dict__.get('_think_filter')
            for what, piece in (held.flush() if held is not None else ()):
                if what == 'thought':
                    self._thought_event({'text': piece})
                else:
                    self._answer_text(piece)     # an unfinished «<think» was the answer's own text
            if kind != 'tool_intent':
                self._think_filter = None                   # every answer may start with its own <think> block
            self._thoughts_done()
        if kind != 'text' and self.__dict__.get('_bold_filter') is not None and self._bold_filter.pending:
            self.state.append(self._bold_filter.flush())     # a held «*» is plain text after all
        if kind in ('provider_start', 'completed', 'failed', 'cancelled', 'limited') and not payload.get('session_id'):
            self._bold_filter = None                        # every answer starts outside code
        if kind == 'hook_result':
            from .hooks import show_in_tui
            return show_in_tui(self, payload)
        if kind.startswith('context.'):
            from .compact_ui import compact_event
            return compact_event(self, kind, payload)
        self.goal_repair_event(kind,payload)
        if kind == 'goal.run.state' and getattr(self, '_goal_worker_active', False):
            self._goal_observed = dict(payload)
            # A raw checker receipt precedes final Agent/attempt closure.
            if self._goal_observed.get('state') == 'verified':
                self._goal_observed['state'] = 'checking'
        observed_before = set(self.ui.children)
        self.ui.observe(kind, payload)
        if kind == 'tool_result' and payload.get('name') == 'verify_child':
            for identifier in self.ui.children.keys() - observed_before:
                if identifier in self.ui.verifications and identifier not in self.state.children:
                    if len(self.state.children) >= 64:
                        del self.state.children[next(iter(self.state.children))]
                    self.state.children[identifier] = {'goal': 'Сохранённый результат проверки',
                                                       'phase': self.ui.children[identifier],
                                                       'verification': self.ui.verifications[identifier]}
        for identifier, child in self.state.children.items():
            if identifier in self.ui.verifications:
                child['verification'] = self.ui.verifications[identifier]
        if kind in ('tool_intent', 'tool_result'):
            self._office_seen(kind, payload)
        if kind in ('tool_intent', 'tool_result') and not payload.get('session_id') and self.state.busy:
            # The main agent's own steps, inline in the dialogue (executors stay in the orchestration block).
            from .tool_labels import intent_line, result_mark
            memory_action = payload.get('name') in ('memory', 'skill_manage')
            if kind == 'tool_intent':
                if payload.get('name') == 'update_plan':
                    self._set_plan(payload.get('arguments'))
                line, short = intent_line(payload.get('name'), payload.get('arguments'))
                if memory_action:
                    # The localized past-tense description is only accurate after a receipt.
                    line = short = 'Память' if payload['name'] == 'memory' else 'Скилл'
                self._activity_tool = short
                self._writing = False
                self.__dict__.setdefault('_intents', {})[payload.get('id')] = (payload.get('name'), payload.get('arguments'))
                if payload.get('name') != 'update_plan':          # the plan has its own panel under the input
                    self._step_started(line)
                    if not memory_action:
                        from .transcript_style import step_line
                        shown = step_line('◐', line)
                        from .transcript_style import edit_positions
                        name, args = payload.get('name'), payload.get('arguments')
                        before = (edit_positions(name, args, self._read_for_numbers(args.get('path')))
                                  if name in ('edit_file', 'multi_edit') and isinstance(args, dict) else None)
                        self._intents[payload.get('id')] += (line, shown, time.monotonic(), before,
                                                             getattr(self, '_approval_waited', 0.0))
                        self.state.append(('\n' if not self.state.transcript.endswith('\n') else '') + shown, ui=True)
                        from .live_steps import began
                        began(self, payload.get('id'), name)
            else:
                self._activity_tool = ''
                raw = payload.get('result')
                try:
                    receipt = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    receipt = None
                name = payload.get('name')
                from .live_steps import ended, finished as step_finished
                ended(self, payload.get('id'))
                pending = self.__dict__.get('_intents', {}).pop(payload.get('id'), (None, None))
                pending_name, args = pending[:2]
                args = args if pending_name == name and isinstance(args, dict) else {}
                line, intent_shown, started, positions = pending[2:6] if len(pending) >= 6 and pending_name == name else (None, None, None, None)
                mark = result_mark(receipt)
                if memory_action:
                    line = self._memory_result_line(name, args, receipt)
                    if not isinstance(receipt, dict) or type(receipt.get('ok')) is not bool:
                        mark = ' ✗ запись не подтверждена'
                self._journal_result(name, args, receipt)
                from .transcript_style import change_counts, diff_lines, seconds_text, step_line
                ok = mark.startswith(' ✓')
                if payload.get('name') != 'update_plan':
                    self._step_finished(ok)
                    extras = ''
                    if ok and name in ('edit_file', 'multi_edit', 'write_file'):
                        added, removed = change_counts(name, args)
                        extras += (' +%d' % added if added else '') + (' −%d' % removed if removed else '')
                    detail = mark[2:].strip()
                    if detail:
                        extras += ' · ' + (detail[2:] if detail.startswith('· ') else detail)
                    waited = pending[6] if len(pending) >= 7 and pending_name == name else None
                    spent = (time.monotonic() - started - max(0.0, getattr(self, '_approval_waited', 0.0) - waited)
                             if started is not None and waited is not None else
                             (time.monotonic() - started if started is not None else 0.0))
                    if started is not None and spent >= 0.1:
                        extras += ' · ' + seconds_text(spent)
                    if line and ok and name == 'write_file':
                        line = re.sub(r' · [\d.,]+ ?(?:Б|КБ|МБ|ГБ|B|KB|MB)$', '', line)     # the size gives way to +N
                    final = step_line('✓' if ok else '✗', line or '', extras) if line or memory_action else None
                    if final is None:
                        self.state.append(mark + '\n')
                    elif intent_shown and self.state.replace_last(intent_shown, final, ui=True):
                        if self.state.transcript.endswith(final):
                            self.state.append('\n')
                    else:
                        self.state.append(('\n' if not self.state.transcript.endswith('\n') else '') + final + '\n', ui=True)
                    step_finished(self, final, ok)          # three small steps in a row fold into one line
                    if final and name == 'run_command':     # its output, folded under it: a click unfolds
                        from .live_steps import output_panel
                        try:
                            output_panel(self, final, receipt)
                        except Exception:  # noqa: BLE001 - display only
                            pass
                    if final and ok and name in ('edit_file', 'multi_edit', 'write_file'):
                        from .transcript_style import DIFF, DIFF_FULL, DIFF_LESS
                        columns = self.app.output.get_size().columns if hasattr(self, 'app') else 100
                        width = max(24, min(100, columns - 26))
                        shown = diff_lines(name, args, positions=positions, width=width)
                        if shown:                                          # what changed, right under the step
                            block = '\n'.join(shown) + '\n'
                            if not self.state.insert_after_line(final, block, ui=True):
                                self.state.append(block, ui=True)
                            full = diff_lines(name, args, limit=DIFF_FULL, positions=positions, width=width)
                            if len(full) > len(shown):                     # folded: a click on «▸ ещё N строк» unfolds
                                panels = self.__dict__.setdefault('_diff_panels', [])
                                panels.append({'short': block, 'full': '\n'.join(full) + '\n' + DIFF + '  ' + ' ' * 7 + DIFF_LESS + '\n'})
                                del panels[:-60]
                                if self.__dict__.get('_expanded'):         # «Развернуть»: the whole change at once
                                    self.state.replace_last(block, panels[-1]['full'], ui=True)
                elif not ok:
                    self.state.append(('\n' if not self.state.transcript.endswith('\n') else '') + step_line('✗', 'План', ' · ' + mark[2:].strip()) + '\n', ui=True)
            self._after_tool = True
            self._refresh_transcript()
        if kind == 'text':
            self.state.streamed = True
            for what, piece in self._think_split().feed(payload.get('text', '')):
                if what == 'thought':
                    self._thought_event({'text': piece})     # a <think>…</think> block at the start of the answer
                else:
                    self._answer_text(piece)
            self._refresh_transcript()
        elif kind == 'context_compacted':
            self.notice('Контекст сокращён для запроса; полная история сохранена.')
        elif kind == 'answer.cut':
            self.notice('Ответ упёрся в лимит — модель продолжает частями (%s из 2).' % payload.get('times', 1))
        elif kind == 'tool_call.redo':
            self.notice('Вызов инструмента был с ошибкой — модель увидела, что не так, и повторяет.')
        elif kind in ('tool_intent', 'tool_result') or kind.startswith('ultra.') or kind in ('provider_start', 'completed', 'failed', 'cancelled', 'limited'):
            identifier = str(payload.get('session_id', ''))[:128]
            if kind == 'ultra.child_created':
                if self.state.busy and identifier not in self.state.children:
                    self.state.turn_children.add(identifier)
                if len(self.state.children) >= 64:
                    del self.state.children[next(iter(self.state.children))]
                routing = payload.get('routing') if isinstance(payload.get('routing'), dict) else {}
                who = 'Claude Code' if routing.get('executor') == 'claude-code' else routing.get('route') or routing.get('requested_model') or 'исполнитель'
                self.state.children[identifier] = {'goal': clean(payload.get('goal', ''))[:1200], 'phase': 'created', 'who': clean(str(who))[:32], 'verification': 'not_run' if payload.get('verification_contract') else 'not_configured'}
            elif kind in ('ultra.child_event', 'ultra.child_result') and identifier in self.state.children:
                terminal_phases = ('completed', 'failed', 'cancelled', 'limited', 'interrupted')
                previous_phase = self.state.children[identifier]['phase']
                if kind == 'ultra.child_result' or previous_phase not in terminal_phases:
                    self.state.children[identifier]['phase'] = clean(payload.get('status', payload.get('kind', kind)))[:60]
                if kind == 'ultra.child_result' or payload.get('kind') in terminal_phases:
                    self.state.turn_children.discard(identifier)
                    phase = self.state.children[identifier]['phase']
                    if phase != 'completed' and self.state.children[identifier].get('notice_phase') != phase:
                        self.state.children[identifier]['notice_phase'] = phase
                        label = {'limited': 'упёрся в лимит шагов и прислал, что успел', 'failed': 'остановился с ошибкой',
                                 'cancelled': 'остановлен', 'interrupted': 'прерван'}.get(phase, 'исход неизвестен')
                        lanes = self.__dict__.get('_lanes')
                        lane = lanes.lanes.get(identifier) if lanes is not None else None
                        from .ultra_lanes import ROLE_LABELS
                        who = ('Исполнитель ' + str(lane.get('number', '')) + ' · ' + ROLE_LABELS.get(lane['role'], '')
                               + (' · ' + lane['lane'] if lane.get('lane') else '')) if lane else 'Исполнитель ' + identifier[:8]
                        self.notice(who + ' — ' + label + '. Что он сделал: ↓ в пустом поле ввода.')
            name = '' if kind == 'ultra.snapshot_created' else payload.get('name', '')
            child = '' if kind == 'ultra.snapshot_created' else str(payload.get('session_id', ''))[:12]
            label = {'provider_start': 'Запрос модели', 'tool_intent': 'Вызов', 'tool_result': 'Результат',
                     'ultra.snapshot_created': 'Снимок текущих файлов сохранён · история Git не перенесена',
                     'ultra.child_created': 'Создан исполнитель', 'ultra.child_result': 'Итог исполнителя', 'ultra.child_inspected': 'Diff просмотрен',
                     'ultra.integration_intent': 'Интеграция', 'ultra.integration_complete': 'Интегрировано'}.get(kind, self.phase_label(kind))
            if kind == 'ultra.verification_result':
                from .terminal_ui import verification_status
                label = 'Заданная проверка снимка · ' + self.verification_label(self.ui.verifications.get(identifier, 'unknown'))
            elif kind == 'tool_result' and payload.get('name') == 'verify_child':
                label = 'Итог заданной проверки · ' + self.ui.verification_badge()
            elif kind == 'ultra.verification_started':
                label = 'Заданная проверка снимка выполняется'
            if kind == 'ultra.child_event':
                label = 'Исполнитель · ' + self.phase_label(str(payload.get('kind', 'событие')))
            entry = clean(label + (' · ' + name if name else '') + (' · ' + child if child else ''))
            if entry != self._last_workflow:
                self.state.workflow.append(entry)
                self._last_workflow = entry
            from prompt_toolkit.document import Document
            text = '\n'.join(self.state.workflow)
            position = min(self.workflow.buffer.cursor_position, len(text)) if self.app.layout.has_focus(self.workflow) else len(text)
            self.workflow.buffer.set_document(Document(text, position), bypass_readonly=True)
        from .ultra_lanes import lane_event
        lane_event(self, kind, payload)
        self.app.invalidate()

    def command_context(self):
        return CommandContext(surface='tui', session=self.agent is not None,
            busy=self.state.busy, modal=self.pending is not None or self.picker is not None,
            managed=getattr(self.args, '_managed_layout', None) is not None,
            office_draft=getattr(self,'draft_store',None) is not None and self.draft_office_same(),
            goal_available=callable(getattr(self.agent, 'goal_command', None)))

    def open_export(self):
        from .dialogue_export import WARNING,ERROR,valid_snapshot,revoke_export,prepare_destination,public_error
        from prompt_toolkit.widgets import TextArea,Label,Checkbox
        from prompt_toolkit.layout import HSplit
        from prompt_toolkit.layout.dimension import Dimension
        if self.state.busy or self.state.closing or self.pending is not None or self.picker is not None or self.agent is None:
            self.notice(ERROR);return False
        if getattr(self.args,'_managed_layout',None) is not None or self.managed_session() or getattr(self,'claude_selected',False):
            self.notice('Экспорт управляемой сессии здесь недоступен.');return False
        agent,sid,project=self.agent,self.session_id,self.project
        config_path=getattr(self,'config_path',None);connection_info=getattr(self,'connection_info',None)
        normal=self.pending_import;arg_import=getattr(self.args,'_pending_import',None)
        office=getattr(self.terminal,'office_context',None);office_pending=getattr(office,'pending',None)
        def same():
            return (self.agent is agent and self.session_id==sid and self.project==project
                    and not self.state.busy and not self.state.closing and self.pending is None
                    and self.pending_import is normal and getattr(self.args,'_pending_import',None) is arg_import
                    and getattr(self.terminal,'office_context',None) is office and getattr(office,'pending',None) is office_pending
                    and getattr(self,'config_path',None)==config_path and getattr(self,'connection_info',None) is connection_info
                    and not getattr(self,'claude_selected',False)
                    and getattr(self.args,'_managed_layout',None) is None and not self.managed_session())
        try:
            callback=getattr(agent,'export_preview',None)
            if not callable(callback):self.notice(ERROR);return False
            snapshot=callback(session_id=sid,project=project)
            if not same() or not valid_snapshot(snapshot,agent):revoke_export(snapshot);self.notice(ERROR);return False
        except Exception as exc:self.notice(public_error(exc));return False
        self.export_snapshot=snapshot
        target=TextArea(multiline=False,wrap_lines=False)
        self.export_target=target
        new_folder=Checkbox(text='Создать новую личную папку (один уровень)',checked=False)
        self.export_new_folder=new_folder
        def cancel():
            self.close_theme_picker()
        def preview():
            if self.picker is not entry or not same():self.notice(ERROR);return
            try:destination=prepare_destination(target.text,new_parent=new_folder.checked)
            except Exception as exc:self.notice(public_error(exc));return
            creation=('\nПри сохранении будет создана НОВАЯ личная папка: '+str(__import__('pathlib').Path(destination.path).parent)+'. Существующие папки не изменяются.' if destination.new_parent else '\nИспользуется существующая проверенная личная папка.')
            consent=TextArea(text='Tab: поля; PgUp/PgDn: прокрутка.\n'+WARNING+creation+'\nФайл: '+destination.path,
                             read_only=True,scrollbar=True,wrap_lines=True,height=Dimension(min=2,max=6))
            self.export_consent=consent
            text=TextArea(text=snapshot.text,read_only=True,scrollbar=True,wrap_lines=True,height=Dimension(min=2,max=12))
            self.export_text=text
            def save():
                if self.picker is not confirm or not same():self.notice(ERROR);return
                size=self.app.output.get_size()
                if (size.columns<40 or size.rows<12 or consent.window not in self.app.layout.visible_windows
                        or text.window not in self.app.layout.visible_windows
                        or save_button.window not in self.app.layout.visible_windows):
                    self.notice('Увеличьте терминал и просмотрите текст перед сохранением.');return
                # No grant or gate spans the dialog. Backend reacquires and rechecks.
                try:
                    result=agent.export_save(snapshot,destination)
                except Exception as exc:self.notice(public_error(exc));return
                finally:self.close_theme_picker()
                self.notice('Сохранён новый локальный файл: '+destination.path+' · '+str(result['bytes'])+' байт. Ничего не отправлено модели.')
            cancel_button=button('Отмена',handler=cancel)
            save_button=button('Сохранить файл',handler=save)
            confirm=dialog(title='Сохранить точный текст в новый файл?',body=HSplit([
                consent,text]),
                buttons=[cancel_button,save_button],with_background=True)
            self.export_save_button=save_button;self.export_save=save;self.export_confirmation=confirm
            self.picker=confirm;self.app.layout.focus(cancel_button);self.app.invalidate()
        cancel_button=button('Отмена',handler=cancel)
        entry=dialog(title='Экспорт сохранённых user/assistant текстов',body=HSplit([
            Label(WARNING+'\nАбсолютный .txt путь. Папка: существующая проверенная 0700 либо новая (отметьте ниже). До Сохранить ничего не создаётся.'),target,new_folder]),
            buttons=[cancel_button,button('Предпросмотр',handler=preview)],with_background=True)
        self.export_preview=preview;self.export_entry=entry
        self.picker=entry;self.app.layout.focus(cancel_button);self.app.invalidate();return True

    def show_context(self):
        from .context_view import render_context_view, ERROR
        agent, sid, project = self.agent, self.session_id, self.project
        normal = self.pending_import
        arg_import = getattr(self.args, '_pending_import', None)
        office_controller = getattr(self.terminal, 'office_context', None)
        office = getattr(office_controller, 'pending', None)
        callback = getattr(agent, 'context_view', None)
        if not callable(callback) or getattr(self, 'claude_selected', False):
            self.notice(ERROR); return False
        try:
            value = callback(session_id=sid, project=project)
            if (self.agent is not agent or self.session_id != sid or self.project != project
                    or self.state.busy or self.state.closing or self.pending is not None or self.picker is not None
                    or self.pending_import is not normal or getattr(self.args, '_pending_import', None) is not arg_import
                    or getattr(self.terminal, 'office_context', None) is not office_controller
                    or getattr(office_controller, 'pending', None) is not office):
                self.notice(ERROR); return False
            text = render_context_view(value, session_id=sid, project=project,
                pending_import=normal is not None or arg_import is not None, pending_office=office is not None)
        except Exception:
            self.notice(ERROR); return False
        from prompt_toolkit.widgets import TextArea
        from prompt_toolkit.layout.dimension import Dimension
        from .context_meter import reading, sentence
        value = reading(agent)
        text = ('Окно модели: ' + sentence(value) + (' · автосжатие при ' + str(value['threshold']) + '% (/autocompact)'
                                                    if value['threshold'] is not None else ' · автосжатие выключено (/autocompact)')
                + '\n\n' + text)
        close = button('Закрыть', handler=self.close_theme_picker)
        self.context_text = TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True, height=Dimension(min=4, max=18))
        self.picker = dialog(title='Что сохранено и что ожидает следующей задачи',
                             body=self.context_text, buttons=[close], with_background=True)
        self.context_summary = text
        self.app.layout.focus(close); self.app.invalidate()
        return True

    def clear_viewport(self):
        if self.agent is not None:
            probe = getattr(self.agent, 'action_recovery_view', None)
            try:
                if callable(probe) and probe().get('blocked'):
                    self.notice('Сначала просмотрите незавершённое действие в /recover; экран и история сохранены.')
                    return False
            except (ValueError, OSError, sqlite3.Error, SessionStoreError):
                self.notice('Не удалось проверить незавершённые действия. Экран сохранён.')
                return False
        self.state.transcript = ''
        self.dialogue.text = ''
        self.notice('Очищен только экран; история и контекст модели сохранены.')
        return True

    def _memory(self):
        return getattr(getattr(self, 'terminal', None), 'memory', None)

    def _memory_result_line(self, name, args, receipt):
        from .memory import UNCHANGED_NOTE
        from .tool_labels import intent_line
        title = 'Память' if name == 'memory' else 'Скилл'
        target = 'target' if name == 'memory' else 'name'
        if (not isinstance(receipt, dict) or receipt.get('ok') is not True
                or target not in args or receipt.get(target) != args[target]):
            return title
        if receipt.get('note') == UNCHANGED_NOTE:
            return title + ' · без изменений'
        action = receipt.get('action')
        if not action or action != args.get('action'):
            return title
        line, _ = intent_line(name, args)
        memory = self._memory()
        save_actions = ('add', 'patch') if name == 'memory' else ('create', 'patch')
        if memory is not None and action in save_actions:
            self._correction_without_save = False
            from .self_review import announce_learning
            if memory.unlearned() > 0:
                memory.mark_learned()
                announce_learning(self, 'Урок · ' + line, log=False)   # the step line already says it
                return 'Урок · ' + line
            announce_learning(self, line, log=False)   # every self-improvement is announced, with its backup id
        return line

    def _skill_command(self, command):
        """'/<skill> task' → the message with the skill text (None: not a skill command; False: refused)."""
        from .memory import skill_command
        return skill_command(self._memory(), command)

    def _journal_result(self, name, arguments, data):
        """A failed step of the main agent goes to the project's mistakes journal (memory.py)."""
        memory = self._memory()
        if memory is None or not isinstance(data, dict) or name in ('update_plan', 'recommend_execution_mode'):
            return
        path = arguments.get('path') or arguments.get('cwd')
        if data.get('ok') is False or ('error' in data and data.get('ok') is not True):
            error = data.get('error')
            code = error.get('code') if isinstance(error, dict) else None
            text = (error.get('message') if isinstance(error, dict) else error) or code or 'ошибка'
            if code in ('cancelled', 'awaiting_person'):
                return
            memory.record('tool_error', tool=name, code=code, error=text, path=path)
        elif name == 'run_command' and isinstance(data.get('exit_code'), int) and data['exit_code'] != 0:
            argv = arguments.get('argv')
            memory.record('command_failed', exit_code=data['exit_code'],
                          command=' '.join(map(str, argv))[:160] if isinstance(argv, list) else '')

    @staticmethod
    def _approval_path(request):
        preview = request.get('preview')
        return preview.get('path') if isinstance(preview, dict) else None

    def memory_command(self, name, arguments=''):
        memory = self._memory()
        if memory is None:
            self.notice('Память и скиллы выключены в этом запуске (Office, управляемая копия или --no-memory).')
            return True
        if name == '/skills':
            self.notice(memory.skills_text())
            return True
        argument = ' '.join(str(arguments).split())
        if name == '/me':
            from .user_model import me_command
            self.notice(me_command(memory, argument))
            return True
        if name == '/self' and argument == 'verify':
            from .bench_ui import verify
            return verify(self)
        if name == '/self':
            if argument.startswith('patch apply '):      # slow (copy + checks): in a thread, self_patch.py
                from .self_patch import start_apply
                return start_apply(self, getattr(memory, 'state', None), argument[len('patch apply '):])
            from .self_rules import self_command
            self.notice(self_command(memory, argument))
            return True
        if name == '/history' or argument.startswith('review'):
            from .self_review import review_command
            self.notice(review_command(self.terminal, name, argument))
            return True
        if argument in ('clear user', 'clear project'):
            try:
                memory.clear(argument.split()[1])
                self.notice('Память «' + ('о вас' if argument.endswith('user') else 'о проекте') + '» очищена.')
            except (OSError, ValueError) as exc:
                self.notice('Не очищено: ' + clean(str(exc)))
            return True
        if argument:
            self.notice('/memory · /memory clear user · /memory clear project · /memory review on|off')
            return True
        from .self_review import review_status
        self.notice(memory.view_text() + review_status(self.terminal))
        return True

    def _custom_menu(self):
        """Your own commands for the command menu (custom_commands.py). A missing module (a folder unpacked halfway)
        leaves the menu without them rather than taking the whole screen down on every redraw."""
        try:
            from .custom_commands import menu
        except ImportError:
            return []
        state = getattr(getattr(getattr(self, 'terminal', None), 'memory', None), 'state', None)
        return menu(state, self.project)

    def _route_command(self, value, command, skill_request, shown):
        """The local commands of the input line (/sessions, /models, /theme…). _NOT_A_COMMAND when the text goes
        on to the model (a plain message or a skill call)."""
        try:
            parsed = None if skill_request is not None else parse_local_command(command)
        except LocalCommandError as exc:
            from . import plugins          # an unknown /name may belong to a plugin (prints locally)
            handled = plugins.run_local_command(self, command)
            if handled is not None:
                return handled
            self.notice(str(exc)); return False
        if parsed is not None:
            reason = parsed.spec.unavailable(self.command_context(), parsed.arguments)
            if reason or self.state.closing:
                self.notice(reason or 'Сессия закрывается; ввод сохранён.'); return False
            command = command if parsed.spec.name in ('/learn', '/preferences') else parsed.text
            if parsed.spec.name == '/draft':
                return self.open_draft()
            if parsed.spec.name == '/drafts':
                return self.open_shelf()
            if parsed.spec.name in ('/selftest', '/selftest+'):
                from .selftest import open_selftest
                return open_selftest(self, live=parsed.spec.name == '/selftest+')
            if parsed.spec.name in ('/commands', '/agent'):
                from .custom_commands import command as custom_command
                return custom_command(self, parsed.spec.name, parsed.arguments)
            if parsed.spec.name == '/sync':
                from .sync_ui import command as sync_command
                return sync_command(self, parsed.arguments)
            if parsed.spec.name == '/report':
                from .crash_report import command as report_command
                return report_command(self, parsed.arguments)
            if parsed.spec.name == '/format':
                from .formatting import command as format_command
                return format_command(self, parsed.arguments)
            if parsed.spec.name == '/rules':
                rules = getattr(self.terminal, 'permission_rules', None)
                self.notice(rules.command(parsed.arguments) if rules is not None else 'Правила разрешений недоступны в этом запуске.')
                return True
            if parsed.spec.name == '/statistic':
                from .usage_stats import command as statistic_command
                return statistic_command(self, parsed.arguments)
            if parsed.spec.name == '/backup':
                from .backup_ui import open_backup
                return open_backup(self, parsed.arguments)
            if parsed.spec.name == '/window':
                from .window_ui import window_command
                return window_command(self, parsed.arguments)
            if parsed.spec.name == '/local':
                from .local_models import open_local
                return open_local(self, parsed.arguments)
            if parsed.spec.name in ('/doctor', '/doctor+'):
                from .doctor import open_doctor
                return open_doctor(self, fix=parsed.spec.name == '/doctor+')
            if parsed.spec.name == '/rewind':
                from .rewind import open_rewind
                return open_rewind(self)
            if parsed.spec.name == '/diff':
                from .changes_view import open_changes
                return open_changes(self, parsed.arguments)
            if parsed.spec.name == '/editor':
                return self.open_editor()
            if parsed.spec.name == '/rename':
                return self.open_rename()
            if parsed.spec.name == '/export':
                return self.open_export()
            if parsed.spec.name == '/context':
                return self.show_context()
            if parsed.spec.name in ('/memory', '/skills', '/history', '/self', '/me'):
                return self.memory_command(parsed.spec.name, parsed.arguments)
            if parsed.spec.name == '/bench':
                from .bench_ui import command as bench_command
                return bench_command(self, parsed.arguments)
            if parsed.spec.name == '/mcp':
                mcp = getattr(self.terminal, 'mcp', None)
                self.notice(mcp.command(parsed.arguments) if mcp is not None else
                            'MCP выключен в этом запуске (Office, управляемая копия или --no-mcp).')
                return True
            if parsed.spec.name == '/diagnostics':
                from .diagnostics import command_text
                self.notice(command_text(self._core_tools())); return True
            if parsed.spec.name == '/image':
                from .images import image_command
                return image_command(self, parsed.arguments)
            if parsed.spec.name == '/hooks':
                hooks = getattr(self.terminal, 'hooks', None)
                self.notice(hooks.command(parsed.arguments) if hooks is not None else
                            'Хуки выключены в этом запуске (Office или управляемая копия).')
                return True
            if parsed.spec.name == '/btw':
                from .btw import open_popup
                return open_popup(self, parsed.arguments)
            if parsed.spec.name in ('/git-update', '/check-update', '/update'):
                from .update_ui import command as update_command
                if parsed.spec.name == '/update':
                    from .update_ui import update_now
                    return update_now(self)
                sub = {'/check-update': 'check'}.get(parsed.spec.name)
                return update_command(self, sub or parsed.arguments)
            if parsed.spec.name == '/thoughts':
                return self.thoughts_ui.command(parsed.arguments)
            if parsed.spec.name in ('/pro', '/route'):
                from .ultra_router import local_command
                return local_command(self, parsed.spec.name, parsed.arguments)
            if parsed.spec.name in ('/compact', '/autocompact'):
                from .compact_ui import autocompact_arguments, compact_command
                return compact_command(self, parsed.arguments if parsed.spec.name == '/compact' else autocompact_arguments(parsed.arguments))
            if parsed.spec.name == '/stop':
                if not self.state.busy:
                    self.notice('Нет активной задачи в этом окне. Ничего не запущено; история и разрешения сохранены.')
                    return False
                self.cancel()
                self.notice('Останавливаю: задача прервётся сразу, как только текущий вызов вернёт управление; '
                            'в диалоге появится «Остановлено.». Уже сделанные правки и команды не откатываются.')
                return True
            if parsed.spec.name == '/clear':
                return self.clear_viewport()
            if parsed.spec.name == '/expand':
                from . import expand_ui
                expand_ui.toggle(self)
                return True
            if parsed.spec.name in ('/plan', '/yolo', '/yolo+', '/default', '/ask'):
                from .permission_ui import command as permission_command
                return permission_command(self, parsed.spec.name)
            if parsed.spec.name == '/effort':
                try:
                    self.notice(effort_status(self.model, parsed.arguments))
                except LocalCommandError as exc:
                    self.notice(str(exc)); return False
                return True
            if parsed.spec.name == '/secure':
                from .secure import command as secure_command
                return secure_command(self, parsed.arguments)
            if parsed.spec.name == '/extreme':
                from .extreme import command as extreme_command
                return extreme_command(self, parsed.arguments)
            if parsed.spec.name == '/remote':
                from .remote import command as remote_command
                return remote_command(self, parsed.arguments)
            if parsed.spec.name == '/autotemp':
                from .autotemp import command as autotemp_command
                return autotemp_command(self, parsed.arguments)
            if parsed.spec.name == '/think':
                from .think import command as think_command
                return think_command(self, parsed.arguments)
            if parsed.spec.name == '/temperature':
                from .temperature import command as temperature_command
                return temperature_command(self, parsed.arguments)
            if parsed.spec.name == '/rage':
                from .rage import command as rage_command
                return rage_command(self, parsed.arguments)
            if parsed.spec.name == '/ragegoal':
                from .rage import goal_command
                return goal_command(self, parsed.arguments)
            if parsed.spec.name == '/goal':
                try:
                    return self.goal_run_command(parsed.arguments)
                except (ValueError, OSError, sqlite3.Error, SessionStoreError) as exc:
                    self.notice('Цель не изменена: ' + str(exc)); return False
                return True
        if command == '/sessions':
            self.open_navigation('sessions', simple=True); return True     # the list by name (Ctrl+O: projects too)
        if command == '/resume' or command.startswith('/resume '):
            return self.resume_latest(command[len('/resume'):].strip())
        if command == '/new':
            self.preview_new_session(); return True
        if command == '/workspace':
            from .cli import MANAGED_NOTICE
            self.notice((MANAGED_NOTICE + ' Office: явный office-managed-resume допустим только при неизменном runtime и подтверждённом неактивном состоянии. Старые сессии без привязки и неизвестные исходы блокируются; живые агенты не восстанавливаются. Смена основной модели требует нового запуска HOST.') if (getattr(self.args, 'managed_office_fresh', False) or getattr(self.args, 'managed_office_resume', False)) else MANAGED_NOTICE if getattr(self.args, '_managed_layout', None) else 'workspace create SOURCE FRESH_DEST · workspace open NAMESPACE'); return True
        if getattr(self.args, '_managed_layout', None) and command.split(maxsplit=1)[0:1] in (['/projects'], ['/claude'], ['/host']):
            self.notice('Управляемая Python-копия: проект фиксирован; внешние host/native переходы отключены. /workspace — границы.'); return True
        if command.split(maxsplit=1)[0:1] == ['/claude']:
            if command == '/claude' or command == '/claude status': self.show_claude()
            elif command == '/claude login-plan':
                if not self.state.busy and self.pending is None and not self.state.closing: self.claude_login_plan()
            else: self.notice('/claude [status|login-plan]. Offline-проверка запускается явной кнопкой в панели.')
            return True
        if getattr(self, 'claude_selected', False) and command.split(maxsplit=1)[0:1] in (['/recover'], ['/routes'], ['/projects'], ['/import'], ['/host']):
            self.notice('Claude live отключён. Сначала явно вернитесь к прежней модели через /claude; контекст и маршрут сохранены.'); return False
        if command.split(maxsplit=1)[0:1] == ['/undo']:
            if self.pending is None and not self.state.closing:
                self.open_undo()
            return True
        if command.split(maxsplit=1)[0:1] == ['/redo']:
            if self.pending is None and not self.state.closing:
                self.apply_redo()
            return True
        if command.split(maxsplit=1)[0:1] == ['/recover']:
            if command != '/recover':
                self.notice('/recover не принимает аргументы; выберите сохранённую задачу в панели.')
            elif self.pending is None and not self.state.closing:
                self.open_recovery()
            return True
        if command.split(maxsplit=1)[0:1] == ['/routes'] and self.pending is None and not self.state.closing:
            if command != '/routes':
                self.notice('/routes не принимает аргументы. Ограничение helper выбирается через отдельное подтверждение в панели.')
            else:
                self.show_routes()
            return True
        if command == '/import clear' and self.pending is None and not self.state.closing:
            self.import_generation += 1
            self.pending_import = None
            self.args._pending_import = None
            self.notice('Ожидающий импорт отменён. Уже отправленный запрос это не отзывает.')
            return True
        if self.pending is None and not self.state.closing:
            if command == '/help':
                from .help_view import render
                self.notice(render(self.command_context())); return True
            if command == '/status':
                self.notice((self.status_summary() or self.ui.status_line() + '\n') + 'Сессия ' + self.session_id + '\n' + self.project); return True
        if self.pending is None and not self.state.closing and self.picker is None:
            # The look also changes while the agent works (3.12, a friend: «темы менять на ходу во время задачи»)
            if command == '/theme':
                self.open_theme_picker(); return True
            if command.startswith('/theme '):
                if command[7:].strip().split()[:1] in (['accent'], ['акцент'], ['цвет']):
                    from .accent import command as accent_command
                    return accent_command(self, command[7:].strip().partition(' ')[2])
                try:
                    self.ui.set_theme(command[7:].strip())
                except (ValueError, OSError) as exc:
                    self.notice(str(exc))
                self.app.invalidate(); return True
            if command == '/fonts':
                from .fonts_ui import open_fonts
                open_fonts(self); return True
        if self.state.busy or self.pending is not None or self.state.closing:
            from . import message_queue
            if message_queue.offer(self, value, command, skill_request, shown):
                return True                     # waits in the queue; sent after this answer
            # A short toast, not a line inside the answer being written (it would end up in «копировать ответ»).
            self._toast('Дождитесь завершения задачи или остановите её Ctrl-C. Ввод сохранён.', 4)
            return False
        if command.split(maxsplit=1)[0:1] == ['/import-office']:
            return self.preview_office_context(command)
        if command.split(maxsplit=1)[0:1] in (['/office'], ['/workflow']):
            handler = getattr(self.terminal, 'office_command', None)
            self.notice(handler(command) if callable(handler) else 'Исполнители Workflow недоступны в этом запуске: нужен --ultra (не HOST Office и не управляемая копия).')
            return True
        if command.split(maxsplit=1)[0:1] == ['/autonomy']:
            handler = getattr(self.terminal, 'autonomy_command', None)
            if self.agent is None or not callable(handler) or getattr(self, 'claude_selected', False):
                self.notice('Автономность недоступна для выбранного исполнителя. Права не изменены.'); return False
            try:
                self.notice(handler(command))
            except (ValueError, OSError, sqlite3.Error) as exc:
                self.notice('Ошибка команды: ' + str(exc) + '\nТекущее состояние: ' + self.ui.status_line()); return False
            return True
        if command in ('/quit', '/exit'):
            self.request_exit(); return True
        if command in ('/preferences', '/preferences list', '/learn personal', '/learn personal list'):
            self.open_preferences(); return True
        if command in ('/learn', '/learn list'):
            self.open_learning(); return True
        if is_learning_command(command):
            self.notice(learning_reply(self.agent, command)); return True
        if command == '/settings':
            from .settings_ui import open_settings
            open_settings(self); return True
        if command == '/fonts':
            from .fonts_ui import open_fonts
            open_fonts(self); return True
        if command == '/storage':
            self.show_storage(); return True
        if command == '/projects':
            self.open_projects(); return True
        if command.startswith('/projects '):
            self.preview_project(command[len('/projects '):].strip()); return True

        if command.split(maxsplit=1)[0:1] == ['/import']:
            if import_subcommand(command):     # picker of native sessions, all, memory, file
                self.import_command(import_subcommand(command)); return True
            try:
                selection = parse_import_command(command)
                if selection is None:
                    self.import_path_dialog()
                else:
                    self.preview_context_import(*selection)
            except ValueError as exc:
                self.notice(str(exc))
            return True
        if command == '/models' or command.startswith('/models '):
            requested = command[len('/models'):].strip()
            if not requested:
                return self.open_model_picker() is not False       # the window (models_ui.py)
            if requested in ('status', 'подробно'):
                requested = None                                    # the technical details, as before
            self.show_models(requested); return True
        if command == '/host':
            self.show_host(); return True
        if command.split()[:2] == ['/host', 'office'] or command.split()[:2] == ['/host', 'офис']:
            from .host_office import open_window
            return open_window(self)
        if command == '/theme':
            self.open_theme_picker(); return True
        if command.startswith('/theme '):
            if command[7:].strip().split()[:1] in (['accent'], ['акцент'], ['цвет']):
                from .accent import command as accent_command
                return accent_command(self, command[7:].strip().partition(' ')[2])
            try:
                self.ui.set_theme(command[7:].strip())
            except (ValueError, OSError) as exc:
                self.notice(str(exc))
            self.app.invalidate(); return True
        if command == '/mode':
            self.open_picker('mode'); return True
        if command == '/complexity':
            self.open_picker('complexity'); return True
        if command.startswith('/mode '):
            try:
                from .mode_tools import mode_name
                wanted = mode_name(command[6:].strip())
                self.modes.set_mode(wanted)
                self.ui.mode = self.modes.mode
                self.args.mode = wanted
                from .ultra_lanes import mode_changed
                mode_changed(self)
            except ValueError as exc:
                self.notice(str(exc))
            self.app.invalidate(); return True
        if command.startswith('/') and skill_request is None:
            self.notice('Неизвестная команда. /help — список команд.'); return False
        return _NOT_A_COMMAND


    def submit(self, value):
        # Set by the interface for a message it sends on the person's behalf: the dialogue shows this short
        # notice instead of "Вы › <the model-facing text>".
        shown = self.__dict__.pop('_submit_shown_as', None)
        if getattr(self,'external_editor_running',False):return False
        command = value.strip()
        if not command:
            return False
        if command.startswith('!') and not shown:
            from .shell_bang import submit as bang
            if bang(self, command):            # «!команда»: your own shell command, as in OpenCode
                return True
        # A module function, not a method: some callers drive submit() on a light stand-in object.
        from .memory import skill_command
        skill_request = skill_command(getattr(getattr(self, 'terminal', None), 'memory', None), command)
        if skill_request is None and command.startswith('/'):
            # Your own Markdown commands and agents (custom_commands.py): they travel like a skill call.
            from .custom_commands import request as custom_request, agent_message, init_request
            state = getattr(getattr(getattr(self, 'terminal', None), 'memory', None), 'state', None)
            try:
                skill_request = (init_request(self.project, command) or custom_request(state, self.project, command)
                                 or agent_message(state, self.project, command))
            except OSError:
                skill_request = None
        routed = self._route_command(value, command, skill_request, shown)
        if routed is not _NOT_A_COMMAND:
            return routed
        if getattr(self, 'claude_selected', False):
            self.notice('Claude live отключён. Задача не отправлена; fallback отсутствует, черновик и импорт сохранены. /claude — явный возврат.'); return False
        if len(value) > 65536:
            self.notice('Задача превышает 65536 символов.'); return False
        if self.agent is None:
            self.notice('Задача не отправлена: модель не подключена. /host или /models. Ввод сохранён.')
            return False
        try:
            request,attachment=self.attachment_request(value)
        except Exception:
            return self.attachment_error()
        if skill_request is not None:
            request = skill_request if request == value else request.replace(value, skill_request, 1)
        if not shown and getattr(self, 'ragegoal', None) is not None:
            from .rage import rewrite as rage_rewrite
            request = rage_rewrite(self, value, request)       # answers to its questions, guidance after a pause
        if self.pending_import is not None:
            request = self.pending_import.as_message()['content'] + '\n\nNEXT EXPLICIT USER TASK (takes precedence over archive):\n' + value
            if len(request)>65536:
                self.notice('Контекст и задача превышают 65536 символов; ничего не отправлено.');return False
        from .btw import with_btw
        request = with_btw(self, request)          # «В основной чат» in /btw: the side conversation goes along once
        from .images import ImageError, chip, for_submit
        try:
            images, image_notice = for_submit(self, value)      # images.py: /image and image paths in the text
        except ImageError as exc:
            self.notice(str(exc)); return False
        if image_notice:
            self.notice(image_notice)
        if images:
            request += self.agent.request_extras.stage_images(images)
        if self._recovery_blocked_now() and self._acknowledge_requests():
            self.recovery_pending = False        # what was cut off is on record for the model; the message goes out
        if getattr(self, 'recovery_pending', False) and self._recovery_blocked_now():
            # One blocker, one path: the journal must be resolved first. Do not answer with a second,
            # different instruction (/draft); open the recovery dialog. The typed text stays in the input.
            if time.monotonic() - getattr(self, '_blocked_hint_at', 0) > 30:
                self._blocked_hint_at = time.monotonic()
                self.notice('Сообщение не отправлено: сначала разберите прошлый запрос в открывшемся окне. Текст остался в поле ввода.')
            self.open_recovery()
            return False
        draft_nonce=self.draft_before_submit(value)
        if draft_nonce is False:return False
        self._submitted_binding = (self.project, self.session_id)
        self._submitted_import_generation = self.import_generation
        self._submitted_draft = value
        self._submitted_shown = bool(shown)     # sent on the person's behalf: not their typed words
        self._submitted_import = self.pending_import
        self.pending_btw = None
        if self.pending_import is not None:
            self.notice('Подтверждённый архив добавлен к этой задаче; архивные команды не выполняются.')
            self.pending_import = None
            self.args._pending_import = None
        from .self_review import cancel_review
        cancel_review(self)               # the person's next message wins over a running background review
        self.terminal.cancel_event.clear()
        self.state.turn_children.clear()
        if getattr(self, 'thoughts_ui', None) is not None:
            self.thoughts_ui.turn_started(value)      # a digest being written gives the provider back
        self.state.busy = True
        self._turns_sent = self.__dict__.get('_turns_sent', 0) + 1
        self.state.streamed = False
        self._turn_started = time.monotonic()
        try:
            log = self._undo_log()
            if log is not None:
                log.begin_turn(self._message_count())
        except Exception:  # noqa: BLE001
            pass
        snapshots = getattr(self._core_tools(), 'snapshots', None) if callable(getattr(self, '_core_tools', None)) else None
        if snapshots is not None:
            snapshots.new_turn(value)           # its first change records the project first (/backup)
        if getattr(self, 'plan', None) and all(status == 'done' for status, _ in self.plan):
            self.plan = []
        self._activity_tool = ''
        self._after_tool = False
        self._steps, self._step_count, self._writing = [], 0, False
        self._office_offer = self._office_call = None
        self._correction_without_save = False
        if self._memory() is not None:
            from .memory import looks_like_correction
            answered = '[unicore] › ' in self.state.transcript
            # The reminder is decided from the typed words only, never from imported or attached text.
            self._memory().expect_lesson('' if shown else value, after_answer=answered)
            if answered and not shown and looks_like_correction(value):
                self._memory().record('correction', text=value[:200])
                self._correction_without_save = True
        self.state.gap(1)
        self.state.append(('◆ ' + shown if shown else 'Вы › ' + _shown_message(value).replace('\n', '\n     ')) + chip(images) + '\n\n[unicore] › ')
        self._answer_open = True             # notices until _finished belong to this answer
        self._refresh_transcript()
        from .rage import max_turns as rage_turns
        if not hasattr(self, '_everyday_turns'):
            self._everyday_turns = getattr(self.agent, 'max_turns', 20)
        try:
            self.agent.max_turns = rage_turns(self._everyday_turns)      # /rage: up to 120 model turns
        except (AttributeError, TypeError):
            pass
        from . import message_queue as _queue
        try:
            self.agent.steer_source = lambda: _queue.take_asap(self)    # ▸ messages: after the current step
        except AttributeError:
            pass
        self.worker = threading.Thread(target=self._work, args=(request,draft_nonce,attachment), name='unicore-tui-turn', daemon=False)
        try:self.worker.start()
        except Exception:
            self.worker=None;self.state.busy=False
            if self.pending_import is None and self.import_generation==self._submitted_import_generation:
                self.pending_import=self._submitted_import;self.args._pending_import=self.pending_import
            self.attachment_finished(attachment,False)
            self.notice('Задача не запущена; ввод сохранён. /draft — проверка локальной копии.')
            return False
        return True

    def _work(self, prompt, draft_nonce=None, attachment=None):
        from .attempts import RecoveryRequired
        from .execution_policy import PolicyStartError
        from .old_office_context import OldOfficeContextError
        from .engine import TurnLimitError
        result, error, recovery_blocked, limited, stopped = None, None, False, False, False
        provider_failure = None
        try:
            from .execution_policy import run_agent_turn
            callback = lambda text: run_agent_turn(self.agent, self.modes, text, self.terminal.cancel_event)
            note = getattr(self, '_undo_note', '')
            if note:
                self._undo_note = ''
                prompt = note + '\n\n' + prompt
            ran = getattr(self, '_bang_note', '')
            if ran:
                self._bang_note = ''
                prompt = ran + '\n\n' + prompt
            controller = getattr(self.terminal, 'office_context', None)
            result, policy_notice = controller.run(prompt, callback) if controller is not None else callback(prompt)
            hooks = getattr(self.terminal, 'hooks', None)
            if hooks is not None:
                hooks.after_turn()          # hooks.py: the person's after_turn commands, shown as steps
                hooks.flush_display()
            if policy_notice:
                # When the agent proposed the office, the dialog that follows says it better than this notice.
                self._dispatch(lambda text=policy_notice: None if self.office_offer_pending() else self.notice(text))
        except (PolicyStartError, OldOfficeContextError) as exc:
            recovery_blocked = True
            error = str(exc)
        except TurnLimitError:
            limited = True       # not an error: the work is saved and «продолжай» continues it
        except RecoveryRequired as exc:
            recovery_blocked = getattr(exc, 'prompt_not_persisted', False) is True
            error = ('Задача не отправлена: сначала разберите журнал через /recover.' if recovery_blocked else
                     'Работа остановлена журналом действий. Часть запроса могла быть выполнена; разберите /recover, не повторяйте автоматически.')
        except _context_budget_error() as exc:
            # Raised before the model is called: the window is too small for this request.
            error = context_budget_text(exc)
            recovery_blocked = exc.before_any_request is True   # nothing of this task was sent: the text is not "possibly sent"
        except BaseException as exc:
            stopped = isinstance(exc, KeyboardInterrupt) and self.terminal.cancel_event.is_set()   # the person's Ctrl-C
            error = 'Остановлено.' if isinstance(exc, KeyboardInterrupt) else (clean(str(exc)) or type(exc).__name__)
            from .provider import ProviderError
            cause = exc if isinstance(exc, ProviderError) else exc.__cause__
            if isinstance(cause, ProviderError) and not isinstance(exc, KeyboardInterrupt):
                provider_failure = {'refused': getattr(cause, 'refused', False) is True}
        def completed():
            self.attachment_finished(attachment,error is None)
            self._provider_card_next = provider_failure is not None
            # Settled, not "possibly sent": the person's own stop, or the journal refused before anything was sent.
            self.draft_work_finished(draft_nonce,error is None,stopped=(stopped and provider_failure is None) or recovery_blocked)
            self._provider_card_next = False
            self._finished(result,error,recovery_blocked,provider_failure=provider_failure)
            if limited and not self.state.closing:
                self.notice(TURN_LIMIT_NOTICE.format(getattr(self.agent, 'max_turns', '?')))
                self._restore_draft(CONTINUE_WORD)
            if getattr(self, 'ragegoal', None) is not None and not self.state.closing:
                from .rage import after_turn as rage_after_turn
                rage_after_turn(self, result, error, limited, stopped)       # /ragegoal: the next step of the goal
        self._dispatch(completed)

    def _settle_draft_after_ack(self):
        """The user has just acknowledged the unknown model request in /recover. The draft guard holds the same
        task as "unknown outcome"; settle it the way /draft does. Nothing is sent. If the user has meanwhile
        typed something else, that text is kept and the old message stays visible in the dialogue."""
        store = getattr(self, 'draft_store', None)
        if store is None or not self.draft_same():
            return
        try:
            pending = store.data['pending']
            if pending is None or pending.get('text') != getattr(self, 'blocked_draft', None):
                return
            typing = self.editor.text
            store.write(typing if typing else pending['text'], None)
            if typing:
                self.blocked_draft = ''   # nothing to put back: the input already holds the newer text
            self.draft_conflict = False
            self.draft_status = 'Черновик: сохранён'
        except Exception:  # noqa: BLE001 - /draft remains the explicit path
            return

    def _restore_draft(self, text):
        """Put a not-sent message back into an empty input with the cursor at its end."""
        if text and not self.editor.text:
            from prompt_toolkit.document import Document
            self.editor.buffer.set_document(Document(text, len(text)))

    def _acknowledge_requests(self):
        """Close everything the journal holds open, without the /recover window. True when nothing blocks any more.

        An action cut off by a crash, a closed window or a stop used to hold every new message until the person
        opened /recover and answered for each one (27.11: «очень неудобно»). By the owner's decision the model does
        that work now: a prepared action is recorded as NOT RUN, a started one as OUTCOME UNKNOWN, NOT REPEATED —
        the same records the window's buttons write — and for a command or an edit that record is a tool result in
        the history, so the model reads it, checks what it needs to and decides what to repeat. Nothing is run
        here. /recover stays for looking at the journal by hand."""
        try:
            unknown = skipped = 0
            for _ in range(8):                                   # the view lists 32 at a time
                view = self.agent.action_recovery_view()
                waiting = [item for item in view.get('actions', []) if item.get('state') in ('prepared', 'started')]
                if not waiting:
                    break
                for item in waiting:
                    started = item['state'] == 'started'
                    self.agent.resolve_action(item['action_id'], item['fingerprint'],
                                              resolution='acknowledge_unknown' if started else 'discard_prepared')
                    if item.get('kind') != 'provider':
                        unknown, skipped = unknown + started, skipped + (not started)
            if self._recovery_blocked_now():
                return False
            if unknown or skipped:
                parts = (['с неизвестным исходом: %d' % unknown] if unknown else []) + (['не запущено: %d' % skipped] if skipped else [])
                self.notice('Прошлая работа оборвалась посреди действий (' + ', '.join(parts) + '). Это записано в историю: '
                            'модель увидит и сама проверит, что повторить. Посмотреть: /recover.')
            return True
        except Exception:  # noqa: BLE001 - the window is still there for it
            return False

    def _resend_after_raise(self):
        text = self.editor.text
        if not text.strip() or self.state.busy or self.state.closing or self.picker is not None:
            return                      # the person already took it over; Enter sends it with the new limit
        if self.submit(text):
            self.editor.text = ''
            self._refresh_transcript()

    def _recovery_blocked_now(self):
        probe = getattr(self.agent, 'action_recovery_view', None) if self.agent is not None else None
        try:
            return bool(callable(probe) and probe().get('blocked'))
        except Exception:  # noqa: BLE001 - unknown means "treat as blocked"
            return True

    def _finished(self, result, error, recovery_blocked=False, provider_failure=None):
        self._answer_open = False
        from .md_tables import align_last_answer
        try:
            align_last_answer(self)             # straight table columns; only spaces inside cells change
        except Exception:  # noqa: BLE001 - presentation only
            pass
        if error and provider_failure is not None and not self.state.closing:
            from .provider_explain import card
            # Keep the user's text, but not in the input while a command is the next step:
            # typed "/recover" must not be glued to the restored message.
            self.blocked_draft = getattr(self, '_submitted_draft', '')
            blocked = self._recovery_blocked_now() and not self._acknowledge_requests()
            self.recovery_pending = blocked
            if not blocked:
                self._settle_draft_after_ack()
                self._restore_draft(self.blocked_draft)
            from .settings_ui import raise_after_cut
            bigger = None if blocked else raise_after_cut(self, error)
            if bigger is not None:
                # 29.11: the answer hit max_output — raise the limit (/settings) and send the same message again
                error = None
                self.notice('Ответ упёрся в лимит длины — поднял его до ' + str(bigger) + ' токенов (/settings) и '
                            'отправляю сообщение снова.')
                self.loop.call_later(0.4, self._resend_after_raise)
            else:
                error = card(error, refused=provider_failure.get('refused', False), blocked=blocked)
        elif recovery_blocked and error and getattr(self, 'recovery_pending', False):
            # Same blocker again: do not repeat the card, open /recover with its direct step instead.
            error = None
            self._dispatch(self.open_recovery)
        self.state.busy = False
        self.state.turn_children.clear()
        self.ui.mode = self.modes.mode
        if recovery_blocked and not self.state.closing and not self.terminal.cancel_event.is_set() and getattr(self, '_submitted_binding', (self.project, self.session_id)) == (self.project, self.session_id):
            self.blocked_draft = getattr(self, '_submitted_draft', '')
            self._restore_draft(self.blocked_draft)
            if self.pending_import is None and self.import_generation == getattr(self, '_submitted_import_generation', self.import_generation):
                self.pending_import = getattr(self, '_submitted_import', None)
                self.args._pending_import = self.pending_import
        if error:
            message = clean(str(error))
            if message.startswith('Alpha failed:'):
                message = 'Ошибка выполнения:' + message[len('Alpha failed:'):]
            self.notice(message)
        elif not self.state.streamed and result:
            self.state.append(result); self._refresh_transcript()
        if not error and getattr(self, '_correction_without_save', False):
            self.notice('В этом ответе агент не записал новое правило и не обновил скилл. '
                        'Исправление видно в журнале /memory.')
        self._correction_without_save = False
        from .self_review import after_turn
        after_turn(self, error=error, provider_failure=provider_failure, recovery_blocked=recovery_blocked)
        self.state.append('\n'); self._refresh_transcript()
        for text in self.__dict__.pop('_deferred_notices', []):
            self.notice(text)                   # what the interface said while the answer was being written
        from . import hints_ui
        if error and provider_failure is not None and not self.state.closing:
            hints_ui.after_failure(self)        # what to type next, under the card
        elif error == 'Остановлено.' and not self.state.closing and self._recovery_blocked_now() and not self._acknowledge_requests():
            # A stopped action (not a mere model request) has an unknown outcome (journal): say so now, not at the next Enter.
            self.recovery_pending = True
            hints_ui.show(self, 'stopped', hints_ui.STOPPED, once=False)
        elif not error:
            hints_ui.after_answer(self)         # the first answer taller than the screen: how to read it
        self._flush_announced()                 # lines from announce() that waited for the answer to end
        self.refresh_diff_summary()             # the footer's «/diff +N −M»
        from . import message_queue
        if self.state.closing:
            message_queue.take_back(self)       # kept with the draft, not lost
            self.exit_with_draft(result=0)
        else:
            queued = message_queue.after_turn(self, ok=not error and not self.terminal.cancel_event.is_set())
            if (not queued and not error and not self.terminal.cancel_event.is_set() and self.office_offer_pending()
                    and self.picker is None and self.pending is None):
                self.open_office_offer()
            else:
                self._office_offer = None
            self.app.invalidate()

    def approve(self, name, arguments, *, timeout=None):
        ladder = getattr(self.terminal, 'permissions', None)
        try:
            if ladder is not None and ladder.approves_request(name):
                return True              # YOLO+ never asks; YOLO lets executors' patches and checks through
        except Exception:  # noqa: BLE001 - the card then asks as usual
            pass
        try:
            preview = json.dumps(arguments, ensure_ascii=True, allow_nan=False)
        except (ValueError, TypeError):
            return False
        if len(preview) > (131072 if name in ("verify_child", "verify_goal") else 16384) or self.terminal.cancel_event.is_set():
            self._dispatch(lambda: self.notice('Подтверждение отклонено: действие слишком велико или задача остановлена.'))
            return False
        with self.approval_lock:
            if self.terminal.cancel_event.is_set():
                return False
            request = {'done': threading.Event(), 'allowed': False, 'name': clean(name), 'preview': preview,
                       'expires_at': None if timeout is None else time.monotonic() + max(0, timeout)}
            self._dispatch(lambda: self._show_approval(request))
            while not request['done'].wait(.05):
                if self.terminal.cancel_event.is_set() or (request['expires_at'] is not None and time.monotonic() >= request['expires_at']):
                    request['done'].set()
                    self._dispatch(lambda request=request: self.answer(False) if self.pending is request else None)
                    return False
            return request['allowed'] and not self.terminal.cancel_event.is_set()

    def before_render(self, app):
        self._frame_started = time.perf_counter()
        size = app.output.get_size()
        geometry = (size.columns, size.rows)
        if geometry != getattr(self, '_last_geometry', None):
            self._last_geometry = geometry
            self.dialogue.window.vertical_scroll = 0
            self.dialogue.window.horizontal_scroll = 0
        self.ensure_visible_focus()
        self._preview_highlighted_theme()
        tick = getattr(self, '_btw_tick', None)
        if callable(tick):
            tick()
        from . import fonts_ui
        fonts_ui.preview_tick(self)
        fonts_ui.repaint_if_changed(self, app)
        self._rendering_recovery = self.picker if self.picker is getattr(self, 'recovery_consent', None) else None
        self._rendering_journal = self.picker if self.picker is getattr(self, 'journal_consent', None) else None
        self._rendering_approval = self.pending
        self._rendering_route_consent = self.picker if self.picker is getattr(self, 'route_consent', None) else None
        self._rendering_handoff = self.picker if self.picker is getattr(self, 'handoff_dialog', None) else None

    def approval_rendered(self, app):
        started = self.__dict__.get('_frame_started')
        if started is not None:                  # frame times: «Состояние модели» shows the frame rate (frames.py)
            from .frames import frame
            frame(time.perf_counter() - started)
        journal = getattr(self, '_rendering_journal', None)
        if journal is not None and journal is self.picker and journal is self.journal_consent:
            self.journal_consent_rendered = self.journal_preview.window in app.layout.visible_windows and self.journal_apply.window in app.layout.visible_windows
        recovery = getattr(self, '_rendering_recovery', None)
        if recovery is not None and recovery is self.picker and recovery is self.recovery_consent:
            self.recovery_consent_rendered = self.recovery_consent_text.window in app.layout.visible_windows and self.recovery_consent_show.window in app.layout.visible_windows
        route_request = getattr(self, '_rendering_route_consent', None)
        if route_request is not None and route_request is self.picker and route_request is getattr(self, 'route_consent', None):
            self.route_consent_rendered = self.route_confirm_text.window in app.layout.visible_windows and self.route_apply.window in app.layout.visible_windows
        request = getattr(self, '_rendering_handoff', None)
        if request is not None and request is self.picker and request is getattr(self, 'handoff_dialog', None) and self.handoff_host is not None:
            self.handoff_rendered = self.handoff_preview.window in app.layout.visible_windows and self.handoff_open.window in app.layout.visible_windows
        if self.pending is not None and self.pending is self._rendering_approval and self.approval_text.window in app.layout.visible_windows and self.allow_button.window in app.layout.visible_windows:
            self.pending['rendered'] = True

    def _core_tools(self):
        """The plain local ToolExecutor behind the mode gate, or None (managed, custom or scripted tools)."""
        from .tools import ToolExecutor
        core = getattr(self.modes, 'executor', None)
        return core if type(core) is ToolExecutor and core._managed_layout is None else None

    def _current_for_preview(self, request):
        """Existing text of a file about to be overwritten, for the diff. Read-only; None when unavailable."""
        if request.get('name') not in ('write_file', 'multi_edit'):
            return None
        try:
            args = json.loads(request['preview'])
            core = self._core_tools()
            if core is None or (request['name'] == 'write_file' and args.get('overwrite') is not True):
                return None
            return core._read(core._path(args['path']))
        except Exception:  # noqa: BLE001 - the preview is optional
            return None

    def _show_approval(self, request):
        if self.state.closing or self.terminal.cancel_event.is_set() or request['done'].is_set() or (request.get('expires_at') is not None and time.monotonic() >= request['expires_at']):
            request['done'].set(); return
        self.picker = None
        request["rendered"] = False
        self.pending = request
        self._approval_shown_at = time.monotonic()
        from .approval_card import text as approval_card_text
        self.approval_text.text = approval_card_text(self, request)
        self.approval_text.buffer.cursor_position = 0
        self.app.layout.focus(self.deny_button)
        self.app.invalidate()

    def answer(self, allowed):
        request = self.pending
        if request is None:
            return
        size = self.app.output.get_size()
        reviewable = size.columns >= 40 and size.rows >= 12
        request['allowed'] = bool(allowed) and reviewable and request.get('rendered', False) and (request.get('expires_at') is None or time.monotonic() < request['expires_at']) and not self.state.closing and not self.terminal.cancel_event.is_set()
        if allowed and not reviewable:
            self.notice('Действие отклонено: увеличьте терминал для просмотра подтверждения.')
        if not request['allowed'] and allowed is False and self._memory() is not None:
            self._memory().record('denied', tool=request.get('name'), path=self._approval_path(request))
        self.pending = None
        shown = getattr(self, '_approval_shown_at', None)
        if shown is not None and shown != getattr(self, '_approval_counted', None):
            # The person's thinking time is not the step's time («Правка … · 0,2 с», not 40 с).
            self._approval_waited = getattr(self, '_approval_waited', 0.0) + max(0.0, time.monotonic() - shown)
            self._approval_counted = shown
        request['done'].set()
        self.focus_input()
        self.app.invalidate()

    def cancel(self):
        if self.state.busy:
            self.terminal.cancel_event.set()
            self.answer(False)
            self._toast('Останавливаю…', 6)     # «Остановлено.» follows in the dialogue
        elif self.pending:
            self.answer(False)
        elif self.picker is not None:
            self.close_theme_picker()
        elif self.editor.text:
            self.editor.text = ''
        else:
            jobs = getattr(self.terminal, 'jobs', None)
            running = jobs.running() if jobs is not None else []
            if running:                          # empty input, nothing else to stop: the background commands
                names = ', '.join(clean(job.command())[:60] for job in running[:3])
                def stop_all():
                    for job in running:
                        try:
                            job.stop()
                        except Exception:  # noqa: BLE001 - one stubborn job must not keep the others
                            pass
                threading.Thread(target=stop_all, name='unicore-stop-jobs', daemon=True).start()
                self.notice('Остановлены фоновые команды (%d): %s.' % (len(running), names))

    def request_exit(self):
        if getattr(self,'external_editor_running',False):
            self.notice('Сначала завершите внешнюю программу; исходный черновик сохранён.');return
        self.state.closing = True
        if self.state.busy:
            self.cancel()
        else:
            self.answer(False)
            self.exit_with_draft(result=0)

    def run(self):
        def started():
            import asyncio
            self.loop = asyncio.get_running_loop()
            self._loop_thread = threading.get_ident()      # the only thread that may touch widgets
            # line). An idle screen is never redrawn by a timer.
            async def ticker():
                while True:
                    await asyncio.sleep(0.5)
                    jobs = getattr(self.terminal, 'jobs', None)
                    live = jobs is not None and bool(jobs.running())     # background commands: until the last one ends
                    if self.state.busy:
                        from .live_steps import tick
                        try:
                            if tick(self):           # the running command's time and last output lines
                                self._refresh_transcript()
                        except Exception:  # noqa: BLE001 - display only
                            self._live_step = None
                    if self.state.busy or os.environ.get('HOST_BAR_FILE') or live or getattr(self, '_jobs_live', False):
                        self.app.invalidate()
                    self._jobs_live = live
            self._ticker = self.loop.create_task(ticker())
            self.thoughts_ui.start(self.loop)
            from .update_ui import start_check
            start_check(self)             # GitHub at most every few hours, in the background
            self.draft_start()
            try:
                from . import runtime_settings
                if runtime_settings._state['path'] is None:
                    runtime_settings.load(self.terminal.ui.state_dir)
            except Exception:  # noqa: BLE001 - defaults then
                pass
            try:
                self.folders_start()
            except Exception:  # noqa: BLE001 - the list is a convenience; the window starts anyway
                pass
            self._started.set()
        from .crash_guard import install as guard_keys, record_crash
        guard_keys(self)          # a failing key handler becomes a notice, not a closed window
        found = self.__dict__.pop('_previous_crash', None)
        if found:
            from .crash_report import notice_text
            self.notice(notice_text(found))      # the last run crashed: say so once, with /report
        from .windows_health import injected, injected_text
        foreign = injected_text(injected())      # Windows: ESET or RivaTuner inside this process — the 0xC0000005 cause
        if foreign:
            self.notice(foreign)
        from .platform_compat import ish
        if ish() or os.environ.get('UNICORE_LOOP') == 'select':
            import asyncio
            import selectors

            class _SelectPolicy(asyncio.DefaultEventLoopPolicy):
                def new_event_loop(self):
                    return asyncio.SelectorEventLoop(selectors.SelectSelector())
            try:
                asyncio.set_event_loop_policy(_SelectPolicy())
            except Exception:  # noqa: BLE001 - a compatibility switch never stops the start
                pass
        if os.environ.get('UNICORE_LOOP') == 'selector' and os.name == 'nt':
            # Diagnosis on Windows: asyncio without overlapped I/O (the proactor), for crashes inside Python itself.
            import asyncio
            try:
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            except Exception:  # noqa: BLE001 - a diagnostic switch never stops the start
                pass
        try:
            from .windows_health import is_exhaustion
            for wait in (2, 5, 10, None):
                try:
                    return self.app.run(pre_run=started)
                except OSError as exc:
                    # WinError 10055 before the window opened (no sockets left in Windows): wait it out a few times
                    if wait is None or self._started.is_set() or not is_exhaustion(exc):
                        raise
                    import sys
                    import time
                    print('[unicore] Windows сейчас не даёт открыть соединение (WinError 10055). Жду %d с и пробую снова…'
                          % wait, file=sys.stderr)
                    time.sleep(wait)
        except Exception as exc:
            path = record_crash(self, exc)
            import sys
            print('\n[unicore] Интерфейс закрылся из-за ошибки: ' + type(exc).__name__ + '.'
                  + (' Подробности: ' + str(path) + '.' if path else '')
                  + ' История сохранена — после запуска /resume продолжит последнюю сессию.', file=sys.stderr)
            from .windows_health import is_exhaustion, startup_failure_text
            if is_exhaustion(exc):
                print('\n' + startup_failure_text(exc), file=sys.stderr)   # WinError 10055: name the cause
            raise
        finally:
            self._restore_terminal_colors()
            self.state.closing = True
            self.terminal.cancel_event.set()
            from .self_review import cancel_review
            cancel_review(self, join=2)
            if getattr(self, 'thoughts_ui', None) is not None:
                self.thoughts_ui.stop()
            if self.pending:
                self.pending['allowed'] = False
                self.pending['done'].set()
            if self.worker is not None:
                self.worker.join()
            recovery = getattr(self, 'recovery_thread', None)
            if recovery is not None:
                recovery.join(timeout=2)  # store.close serializes DB reads; late daemon callbacks are discarded
            self.picker = None
            self.draft_close()
