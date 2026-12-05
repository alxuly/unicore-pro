"""How the full-screen dialogue is read and framed.

Scrolling that never takes the focus away from the input, your earlier messages on the arrows, mouse
selection with copy, the live "what is being done" panel under the input, and the compact top and bottom
lines. Presentation only: nothing here talks to a model, runs a tool or changes a permission.
"""
import os
import time

from .terminal_ui import cells, clean, fit

WHEEL_ROWS = 3
COPY_ICON = '❐'
QUIET_DRAFT = ('Черновик: сохранён', 'Черновик: ожидает сохранения')    # routine autosave: not worth a line
KEYS_HELP = ('\nКлавиши\n'
             '  ↑ / ↓ в поле ввода — ваши прошлые сообщения\n'
             '  колесо, тачпад, PgUp/PgDn (Mac: Fn+↑/↓, в Терминале Shift+Fn+↑/↓), Shift+↑/↓ — листать диалог\n'
             '  Esc — к новым сообщениям · Ctrl+Home / Ctrl+End — начало и конец · F6 — режим чтения\n'
             '  F7 или «◇ Мысли» вверху — сводки о работе агента (/thoughts)\n'
             '  F4 или щелчок по имени модели вверху — выбрать модель (/models)\n'
             '  мышь: выделение копирует текст, правая кнопка — выделенное или сообщение, ' + COPY_ICON + ' вверху — последний ответ\n'
             '  родное выделение терминала: с зажатой Fn (Терминал), Option (iTerm2) или Shift')


class ViewMixin:
    # ------------------------------------------------------------------ scrolling

    def following(self):
        """True while the view sticks to the newest text."""
        return getattr(self, '_follow', True)

    def _dialogue_view(self):
        window = self.dialogue.window
        info = window.render_info
        if info is None or info.window_height <= 0:
            return None
        content, width, prefix = info.ui_content, info.window_width, window.get_line_prefix

        def rows_of(line):
            try:
                return max(1, content.get_height_for_line(line, width, prefix))
            except Exception:  # noqa: BLE001 - a line added after the last frame
                return 1
        return info, info.window_height, rows_of

    def scroll_dialogue(self, rows):
        """Move the view by about `rows` screen rows (negative = up). The input keeps the focus and its text.

        The window scrolls by whole messages lines; a paragraph taller than the window is walked inside."""
        view = self._dialogue_view()
        if view is None or not rows:
            return False
        info, height, rows_of = view
        window, buffer = self.dialogue.window, self.dialogue.buffer
        document = buffer.document
        last = document.line_count - 1
        line = max(0, min(window.vertical_scroll, last))
        sub = window.vertical_scroll_2 if rows_of(line) > height else 0
        bottom, used = last, 0          # the topmost line from which the end of the dialogue is on screen
        for number in range(last, -1, -1):
            used += rows_of(number)
            if used > height:
                break
            bottom = number
        need = abs(rows)
        if rows < 0:
            while need > 0:
                if sub > 0:
                    step = min(sub, need)
                    sub, need = sub - step, need - step
                elif line > 0:
                    line -= 1
                    size = rows_of(line)
                    if size > height:
                        sub, need = size - height, need - height
                    else:
                        need -= size
                else:
                    break
        else:
            while need > 0:
                size = rows_of(line)
                if size > height and sub < size - height:
                    step = min(size - height - sub, need)
                    sub, need = sub + step, need - step
                elif line < bottom:
                    need -= height if size > height else size
                    line, sub = line + 1, 0
                else:
                    break
        size = rows_of(line)
        self._place_dialogue(line, sub, line >= bottom and (size <= height or sub >= size - height))
        return True

    def _place_dialogue(self, line, sub, at_end):
        window, buffer = self.dialogue.window, self.dialogue.buffer
        document = buffer.document
        buffer.exit_selection()
        self._follow = bool(at_end)
        if at_end:
            self._unseen = False
            buffer.cursor_position = len(document.text)
        else:
            info = window.render_info
            columns = max(1, (info.window_width if info is not None else 80) - 2)   # the rail takes two cells
            line = max(0, min(line, document.line_count - 1))
            window.vertical_scroll, window.vertical_scroll_2 = line, sub
            buffer.cursor_position = document.translate_row_col_to_index(line, min(sub * columns, len(document.lines[line])))
        if hasattr(self, 'app'):
            self.app.invalidate()

    def scroll_dialogue_page(self, direction):
        view = self._dialogue_view()
        return self.scroll_dialogue(direction * max(1, view[1] - 2)) if view is not None else False

    def scroll_dialogue_to(self, end):
        """end=True: back to the newest text (and follow it again); False: the very beginning."""
        if end:
            self._place_dialogue(0, 0, True)
        else:
            view = self._dialogue_view()
            fits = view is not None and sum(view[2](n) for n in range(min(self.dialogue.buffer.document.line_count, view[1] + 1))) <= view[1]
            self._place_dialogue(0, 0, fits)
        return True

    def _refresh_transcript(self):
        from prompt_toolkit.document import Document
        off_loop = getattr(self, 'off_loop', None)
        if callable(off_loop) and off_loop():
            self._dispatch(self._refresh_transcript); return     # never change the buffer while it is drawn
        buffer = self.dialogue.buffer
        text = self.state.transcript
        reading = hasattr(self, 'app') and self.app.layout.has_focus(self.dialogue)
        follow = self.following() and not reading
        if not follow and text != buffer.text:
            self._unseen = True
        buffer.set_document(Document(text, len(text) if follow else min(buffer.cursor_position, len(text))), bypass_readonly=True)

    # ------------------------------------------------------------------ your earlier messages on the arrows

    PROMPT_KEEP = 500

    def _prompt_file(self):
        """<state>/prompt-history.jsonl: what you sent, oldest first, so ↑ reaches it after a restart too. Plain
        text, private to the user (0600), like the sessions next to it."""
        state = getattr(getattr(getattr(self, 'terminal', None), 'ui', None), 'state_dir', None)
        return os.path.join(str(state), 'prompt-history.jsonl') if state else None

    def _prompt_list(self):
        prompts = self.__dict__.get('_prompts')
        if prompts is not None:
            return prompts
        prompts = self.__dict__['_prompts'] = []
        path = self._prompt_file()
        if path:
            import json
            try:
                with open(path, encoding='utf-8') as stream:
                    for line in stream.readlines()[-self.PROMPT_KEEP * 2:]:
                        try:
                            item = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(item, str) and item.strip() and (not prompts or prompts[-1] != item):
                            prompts.append(item)
            except OSError:
                pass
            del prompts[:-self.PROMPT_KEEP]
        return prompts

    def _remember_prompt(self, text):
        text = str(text).strip('\n')
        prompts = self._prompt_list()
        if text.strip() and (not prompts or prompts[-1] != text):
            prompts.append(text)
            del prompts[:-self.PROMPT_KEEP]
            path = self._prompt_file()
            if path:
                import json
                try:
                    if os.path.exists(path) and os.path.getsize(path) > 4 * 1024 * 1024:     # trimmed, never endless
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                            stream.writelines(json.dumps(item, ensure_ascii=False) + '\n' for item in prompts)
                    else:
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                        with os.fdopen(fd, 'a', encoding='utf-8') as stream:
                            stream.write(json.dumps(text, ensure_ascii=False) + '\n')
                except OSError:
                    pass                     # the history of this run still works
        self._prompt_at = None
        self._prompt_draft = ''

    def _recall_prompt(self, step):
        """step -1: an older message, +1: a newer one; past the newest your unfinished text comes back."""
        from prompt_toolkit.document import Document
        prompts = self._prompt_list()
        at = getattr(self, '_prompt_at', None)
        position = len(prompts) if at is None else at
        target = position + step
        if not prompts or target < 0 or target > len(prompts) or (at is None and step > 0):
            return False
        if at is None:
            self._prompt_draft = self.editor.text
        text = self._prompt_draft if target == len(prompts) else prompts[target]
        self._prompt_at = None if target == len(prompts) else target
        self.editor.buffer.set_document(Document(text, len(text)), bypass_readonly=True)
        return True

    # ------------------------------------------------------------------ selection and copy

    def _toast(self, text, seconds=2.5):
        self._toast_text, self._toast_until = text, time.monotonic() + seconds
        loop = getattr(self, 'loop', None)
        if hasattr(self, 'app'):
            self.app.invalidate()
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_later(seconds + 0.1, self.app.invalidate)
                except RuntimeError:
                    pass

    def copy_text(self, text, what):
        from .clipboard import copy
        text = str(text).strip('\n')
        if not text.strip():
            self._toast('Нечего копировать')
            return False
        how = copy(text, getattr(getattr(self, 'app', None), 'output', None))
        count = len(text)
        size = (str(count) + ' симв.') if count < 10000 else (str(round(count / 1000)) + ' тыс. симв.')
        if how == 'system':
            self._toast('✓ Скопировано · ' + what + ' · ' + size)
        elif how == 'terminal':
            self._toast('Отправлено в буфер вашего терминала · ' + what + ' · ' + size, 6)
            if not getattr(self, '_copy_help_shown', False):
                from .clipboard import HELP
                self._copy_help_shown = True
                self.notice('Копирование ушло в буфер обмена вашего терминала. ' + HELP)
        else:
            from .clipboard import HELP
            self._toast('Буфер обмена недоступен', 6)
            self.notice('Скопировать не вышло: здесь нет системного буфера обмена, а терминал не принял текст. ' + HELP)
        return bool(how)

    def selected_text(self):
        buffer = self.dialogue.buffer
        if buffer.selection_state is None:
            return ''
        try:
            text = buffer.document.cut_selection()[1].text
        except Exception:  # noqa: BLE001
            return ''
        from .transcript_style import HINT
        return '\n'.join(line for line in text.split('\n') if not line.startswith(HINT))

    def message_text(self, line_number=None):
        """The whole message around a dialogue line; None means the last answer. Tool step lines are left out."""
        from .transcript_style import AGENT, CARD, DIFF, TOOLS, USER, analyze
        lines = list(self.dialogue.buffer.document.lines)
        same = bool(lines) and '\n'.join(lines) == self.state.transcript
        info = analyze(lines, self.state.note_lines() if same else ())
        drawn = self.state.ui_lines() if same else None       # steps and thoughts: not part of the answer
        if line_number is None:
            starts = [number for number, line in enumerate(lines) if line.startswith(AGENT)]
            if not starts:
                return ''
            line_number = starts[-1]
        if not 0 <= line_number < len(lines):
            return ''
        block = info[line_number][0]
        start = end = line_number
        if block == 'note':                  # notices are separated by blank lines
            while start > 0 and lines[start - 1].strip() and info[start - 1][0] == 'note':
                start -= 1
            while end + 1 < len(lines) and lines[end + 1].strip() and info[end + 1][0] == 'note':
                end += 1
        else:
            heads = (USER, AGENT, CARD)
            while start > 0 and info[start - 1][0] == block and not lines[start].startswith(heads):
                start -= 1
            while end + 1 < len(lines) and info[end + 1][0] == block and not lines[end + 1].startswith(heads):
                end += 1
        body = lines[start:end + 1]
        for label in (USER, AGENT):
            if body and body[0].startswith(label):
                body[0] = body[0][len(label):]
        if block == 'user':
            body = [body[0]] + [line[5:] if line.startswith('     ') else line for line in body[1:]]
        elif block == 'agent':
            from .transcript_style import STEP, THINK, THOUGHT, TOOL
            kept = []
            for number, line in enumerate(body, start):
                mine = drawn is None or number in drawn
                if line.startswith((TOOL, DIFF)) or (mine and line.startswith(STEP + (THINK, THOUGHT))):
                    continue
                kept.append(line)
            body = kept
        return '\n'.join(body).strip('\n')

    def copy_selection_or_message(self, line_number=None):
        text = self.selected_text()
        if text.strip():
            return self.copy_text(text, 'выделенное')
        if line_number is None:
            return self.copy_text(self.message_text(), 'последний ответ')
        return self.copy_text(self.message_text(line_number), 'сообщение')

    def _dialogue_mouse(self, mouse_event):
        """Wheel scrolls by a few rows; dragging selects and copies; the right button copies."""
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from prompt_toolkit.selection import SelectionType
        kind = mouse_event.event_type
        if kind == MouseEventType.SCROLL_UP:
            self.scroll_dialogue(-WHEEL_ROWS)
            return None
        if kind == MouseEventType.SCROLL_DOWN:
            self.scroll_dialogue(WHEEL_ROWS)
            return None
        control, buffer = self.dialogue.control, self.dialogue.buffer
        processed = getattr(control, '_last_get_processed_line', None)
        if processed is None:
            return NotImplemented
        position = mouse_event.position
        try:
            index = buffer.document.translate_row_col_to_index(position.y, processed(position.y).display_to_source(position.x))
        except Exception:  # noqa: BLE001
            return NotImplemented
        button = mouse_event.button
        # prompt_toolkit reports (0, 0) for a pointer on the rail or past the text: that is not a place in the dialogue.
        nowhere = position.x == 0 and position.y == 0
        if kind == MouseEventType.MOUSE_DOWN and button == MouseButton.RIGHT:
            self.copy_selection_or_message(None if nowhere else position.y)
            return None
        def finish_drag():
            dragged = getattr(self, '_drag_from', None) is not None and buffer.selection_state is not None
            self._drag_from = None
            if dragged:
                text = self.selected_text()
                if text.strip():
                    self.copy_text(text, 'выделенное')
                else:
                    buffer.exit_selection()
        if nowhere:
            if kind == MouseEventType.MOUSE_UP:
                finish_drag()
            elif kind == MouseEventType.MOUSE_DOWN:
                buffer.exit_selection()
                self._drag_from = None
            return None
        if kind == MouseEventType.MOUSE_DOWN:
            if button in (MouseButton.MIDDLE,):
                return NotImplemented
            now = time.monotonic()
            double = now - getattr(self, '_click_at', 0) < 0.4 and getattr(self, '_click_index', -1) == index
            self._click_at, self._click_index = now, index
            buffer.exit_selection()
            buffer.cursor_position = index
            self._drag_from = index
            if double:
                start, end = buffer.document.find_boundaries_of_current_word()
                if end - start > 0:
                    buffer.cursor_position = index + start
                    buffer.start_selection(selection_type=SelectionType.CHARACTERS)
                    buffer.cursor_position = index + end
                    self.copy_text(self.selected_text(), 'слово')
                self._drag_from = None
            return None
        if kind == MouseEventType.MOUSE_MOVE:
            origin = getattr(self, '_drag_from', None)
            if origin is None or button != MouseButton.LEFT:
                return NotImplemented
            if buffer.selection_state is None:
                if index == origin:
                    return NotImplemented
                buffer.cursor_position = origin
                buffer.start_selection(selection_type=SelectionType.CHARACTERS)
            buffer.cursor_position = index
            return None
        if kind == MouseEventType.MOUSE_UP:
            clicked = getattr(self, '_drag_from', None) is not None and buffer.selection_state is None
            finish_drag()
            if clicked:
                # a click on «Думаю» opens or closes the thoughts; on «▸ ещё N строк» unfolds a change panel
                (self.toggle_live(position.y) or self.toggle_thoughts(position.y) or self.toggle_diff(position.y)
                 or self.toggle_steps(position.y))
            return None
        return NotImplemented

    # ------------------------------------------------------------------ the line between the top bar and the dialogue

    SOURCE_NAMES = {'Host · published metadata': 'модель из HOST', 'General · compatible': 'совместимый API',
                    'Legacy · unclassified': ''}   # the internal labels stay in /status

    def _subtitle(self):
        """Details of the session that used to crowd the bottom line: where the model comes from, the draft."""
        parts = []
        if not getattr(self, 'claude_selected', False):
            source = getattr(getattr(self, 'ui', None), 'model_source_label', '')
            source = self.SOURCE_NAMES.get(source, source)
            if source:
                parts.append(('class:strip', clean(source)))
        draft = getattr(self, 'draft_status', '')
        busy = bool(getattr(getattr(self, 'state', None), 'busy', False))
        if draft and draft not in QUIET_DRAFT and not (busy and 'ожидает подтверждённого' in draft):
            parts.append(('class:strip.warn' if 'конфликт' in draft else 'class:strip', clean(draft)))
        return parts

    def strip_fragments(self):
        width = max(1, (self.app.output.get_size().columns if hasattr(self, 'app') else 80) - 6)
        toast = getattr(self, '_toast_text', '') if time.monotonic() < getattr(self, '_toast_until', 0) else ''
        has_reply = '[unicore] › ' in getattr(self.state, 'transcript', '')
        selected = hasattr(self, 'dialogue') and self.dialogue.buffer.selection_state is not None

        def click(mouse_event):
            from prompt_toolkit.mouse_events import MouseEventType
            if mouse_event.event_type == MouseEventType.MOUSE_UP:
                self.copy_selection_or_message()
            return None
        if toast:
            right = [('class:strip.done', toast)]
        elif selected:
            right = [('class:strip.button', COPY_ICON + ' копировать выделенное', click)]
        elif has_reply:
            right = [('class:strip.button', COPY_ICON + ' копировать ответ', click)]
        else:
            right = []
        right_cells = sum(cells(fragment[1]) for fragment in right)
        room = max(0, width - right_cells - 2)
        reading = hasattr(self, 'app') and hasattr(self, 'dialogue') and self.app.layout.has_focus(self.dialogue)
        if reading:
            left = [('class:strip.live', fit('Чтение · ↑/↓ строка · пробел/b страница · g/G начало/конец · Esc — к вводу', room).rstrip())]
        elif not self.following():
            text = '↑ Выше конца диалога' + (' · ниже есть новое' if getattr(self, '_unseen', False) else '') + ' · Esc — к новым · PgUp/PgDn'
            left = [('class:strip.live', fit(text, room).rstrip())]
        else:
            left, used = [], 0
            for style, text in self._subtitle():
                piece = (' · ' if left else '') + text
                if used + cells(piece) > room:
                    break
                if left:
                    left.append(('class:strip.sep', ' · '))
                left.append((style, text))
                used += cells(piece)
        left_cells = sum(cells(fragment[1]) for fragment in left)
        return left + [('', ' ' * max(1, width - left_cells - right_cells))] + right

    def welcome_text(self):
        from .hints_ui import WELCOME, hint_line
        lines = []
        memory = getattr(getattr(self, 'terminal', None), 'memory', None)
        if memory is not None:
            user, project, skills = len(memory.snapshot['user']), len(memory.snapshot['project']), len(memory.index)
            recurring = len(getattr(memory, 'recurring_lines', []))
            if user or project or skills or recurring:
                lines.append('Память: о вас — ' + str(user) + ', о проекте — ' + str(project) + ', скиллов — ' + str(skills)
                             + (', повторявшихся промахов — ' + str(recurring) if recurring else '') + ' · /memory · /skills')
            else:
                lines.append('Память пока пуста: агент сам запомнит ваши привычки и важное о проекте · /memory')
        lines.append(hint_line(self, WELCOME))
        return '\n'.join(lines)

    # ------------------------------------------------------------------ top bar

    def _brand(self):
        return ' [unicore] '

    def topbar_edges(self):
        """Half-row edges above and below the bar, only for the themes that decorate them (rainbow, vaporwave,
        blocks, cosmos). The plain bar is one solid row: half-block edges in a plain colour leave a hairline gap
        in terminals with line spacing (the macOS Terminal) and cut the bar into strips."""
        if not self.topbar_roomy():
            return False
        from .theme_fx import DECORATED
        return getattr(getattr(self, 'ui', None), 'shown_theme', '') in DECORATED

    def topbar_roomy(self):
        return hasattr(self, 'app') and self.app.output.get_size().rows >= 26

    def topbar_gap(self):
        """An empty row of page under the plain bar on a tall screen: air between the bar and the page."""
        return self.topbar_roomy() and not self.topbar_edges()

    def topbar_edge(self, glyph):
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        from .theme_fx import edge
        ui = getattr(self, 'ui', None)
        decorated = edge(getattr(ui, 'shown_theme', ''), ui.palette, glyph, width, 0) if ui is not None else None
        return decorated or []

    def idle_state(self):
        phase = clean(str(getattr(getattr(self, 'ui', None), 'phase', '') or '')).strip()
        return '● ' + (phase or 'Готов')

    # ------------------------------------------------------------------ what is being done, under the input

    def _step_started(self, line):
        steps = self.__dict__.setdefault('_steps', [])
        steps.append({'line': line, 'state': 'run', 'at': time.monotonic()})
        del steps[:-40]
        self._step_count = getattr(self, '_step_count', 0) + 1

    def _step_finished(self, ok):
        for step in reversed(getattr(self, '_steps', [])):
            if step['state'] == 'run':
                step['state'] = 'ok' if ok else 'fail'
                break

    def work_visible(self):
        from . import agents_ui
        return bool(self.state.busy) or agents_ui.focused(self) is not None

    def work_rows(self):
        """Office/ultra lanes, if any (ultra_lanes.py); the agent's own steps are in the dialogue."""
        from .ultra_lanes import lane_rows
        return lane_rows(self)

    def work_height(self):
        if not self.work_visible():
            return 0
        from . import agents_ui
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        return int(bool(self.state.busy)) + len(agents_ui.rows(self, width)) + self._work_air()

    def _work_air(self):
        """One empty line between the input and the work panel on a tall window (29.11 «слишком тесно»)."""
        try:
            return 1 if self.app.output.get_size().rows >= 34 else 0
        except Exception:  # noqa: BLE001 - tests and the first frame
            return 0

    def work_live(self):
        """(mark, what, seconds): the live step, or thinking / writing the answer."""
        started = getattr(self, '_turn_started', None) or time.monotonic()
        from .theme_fx import enabled as motion
        spinner = '◐◓◑◒'[int((time.monotonic() - started) * (4 if motion() else 1)) % 4]     # turns, not ticks
        running = [step for step in getattr(self, '_steps', []) if step['state'] == 'run']
        if running and self.pending is None:
            step = running[-1]
            return spinner, step['line'], int(time.monotonic() - step['at'])
        if self.pending is not None:
            return '◆', 'ждёт вашего решения: Y — разрешить · N — отказать', None
        thoughts = self.__dict__.get('_thoughts')
        if thoughts is not None and thoughts.live() is not None:
            return spinner, 'думает · Ctrl-T — ' + ('скрыть мысли' if thoughts.open else 'показать мысли'), None
        return spinner, ('пишет ответ' if getattr(self, '_writing', False) else 'думает'), None

    def work_fragments(self):
        """One row under the input: what runs right now on the left; the turn's time, steps and Ctrl-C on the right."""
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        started = getattr(self, '_turn_started', None) or time.monotonic()
        count = getattr(self, '_step_count', 0)
        elapsed = int(time.monotonic() - started)
        right = ('%d:%02d' % (elapsed // 60, elapsed % 60)) + (' · ' + str(count) + ' ' + ('шаг' if count % 10 == 1 and count % 100 != 11 else
                 'шага' if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14 else 'шагов') if count else '') + ' '    # Ctrl-C is in the footer
        mark, what, seconds = self.work_live()
        tail = (' · ' + str(seconds) + ' с') if seconds is not None else ''
        room = max(4, width - cells(right) - 6)
        left = fit(what + tail, room).rstrip()
        gap = max(1, width - 3 - cells(left) - cells(right))
        fragments = [('class:pad', ' '), ('class:work.mark', mark + ' '), ('class:work.live', left), ('class:pad', ' ' * gap),
                     ('class:work.right', right)] if self.state.busy else []
        from . import agents_ui
        for row in agents_ui.rows(self, max(20, width - 1)):        # the office's executors (agents_ui.py)
            if fragments:
                fragments.append(('', '\n'))
            fragments += row
        if fragments and self._work_air():
            fragments = [('', '\n')] + fragments
        return fragments

    def queue_visible(self):
        from .message_queue import pending
        return bool(pending(self))

    QUEUE_ROWS = 3

    def queue_height(self):
        from .message_queue import pending
        count = pending(self)
        return min(count, self.QUEUE_ROWS) + (1 if count > self.QUEUE_ROWS else 0) or 1

    def queue_fragments(self):
        """Above the input: each waiting message on its row, its three buttons on the right (message_queue.py) —
        ✎ edit · ▸ after the current step · ↑ now. Narrow screens get the icons alone."""
        from .message_queue import asap, edit, items, now
        from prompt_toolkit.mouse_events import MouseEventType
        queue = items(self)
        if not queue:
            return []
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        wide = width >= 72
        labels = ((('✎ изменить', '✎'), edit), (('▸ после шага', '▸'), asap), (('↑ сейчас', '↑'), now))
        fragments = []
        for index, value in enumerate(queue[:self.QUEUE_ROWS]):
            def handler(action, index=index):
                def click(mouse_event):
                    if mouse_event.event_type == MouseEventType.MOUSE_UP:
                        action(self, index)
                    return None
                return click
            buttons = []
            for (long, short), action in labels:
                on = action is asap and getattr(value, 'asap', False)
                buttons += [('class:pad', ' '), ('class:queue.button.on' if on else 'class:queue.button',
                                                 ' ' + (long if wide else short) + ' ', handler(action))]
            right = sum(cells(text) for _, text, *_ in buttons)
            mark = '▸ ' if getattr(value, 'asap', False) else ''
            label = ('в очереди ' if index == 0 else ' ' * cells('в очереди ')) if wide else ''
            room = max(6, width - right - 6 - cells(label))
            text = ' ' + mark + fit(' '.join(str(value).split()), max(4, room - cells(mark) - 2)).rstrip() + ' '
            gap = max(1, width - 2 - cells(label) - cells(text) - right)
            fragments += [('class:pad', '  '), ('class:queue.note', label), ('class:queue.chip', text, handler(edit)),
                          ('class:pad', ' ' * gap)]
            fragments += buttons + [('', '\n')]
        if len(queue) > self.QUEUE_ROWS:
            fragments += [('class:pad', '  '), ('class:queue.note', '… ещё ' + str(len(queue) - self.QUEUE_ROWS)
                                                + ' в очереди · ↑ в пустом поле — вернуть все')]
        elif fragments:
            fragments.pop()                                  # no newline after the last row
        return fragments

    # ------------------------------------------------------------------ bottom line

    def mode_badge(self):
        """(badge, detail, style): how actions are approved right now."""
        probe = getattr(getattr(self, 'ui', None), 'autonomy_status', None)
        try:
            label = clean(probe()) if callable(probe) else ''
        except Exception:  # noqa: BLE001
            label = ''
        head, _, detail = label.partition(' · ')
        from .permission_ui import badge
        laddered = badge(self)                # the person's permission mode (permission_modes.py)
        if laddered is not None:
            return laddered
        if getattr(getattr(self, 'agent', None), 'plan_mode', False) is True:
            return 'ПЛАН', 'режим плана: только чтение · /plan — выйти', 'class:mode.plan'
        if head == 'YOLO':
            return 'YOLO', detail, 'class:mode.yolo'
        if head == 'YOLO+':
            return 'YOLO+', detail, 'class:mode.plus'
        if label.startswith('Разрешения:'):
            return 'ALLOW', label, 'class:mode.yolo'
        return 'DEFAULT', '', 'class:mode.default'

    def footer_left(self):
        """The permission pill and what it means in words, then the execution modes as segments."""
        badge, _, style = self.mode_badge()
        from .permission_ui import pill, ladder
        fragments = pill(self, badge, style)
        if getattr(self, 'claude_selected', False):
            return fragments + [('class:status.sep', ' · '), ('class:status.strong', 'Claude experimental · LIVE OFF · без fallback')]
        current = ladder(self)
        # 29.11 «зачем, если выбран YOLO, рядом писать "правки и команды без вопросов"»: the pill says it; what a
        # mode does is in its menu (a click) and in the notice when it changes.
        if current is not None:
            fragments += [('class:mode.hint', ' ⇧Tab')]
        return fragments + [('', '    ')] + self.mode_segments()

    def mode_segments(self):
        """ОДИН АГЕНТ | WORKFLOW | PRO, the current one lit; a click switches (same as /mode)."""
        ui = getattr(self, 'ui', None)
        mode = clean(str(getattr(ui, 'mode', '') or ''))
        modes = getattr(self, 'modes', None)
        current = 'ultra' if getattr(modes, 'ultra', False) and mode == 'multi' else ('multi' if mode == 'multi' else 'single')
        available = bool(getattr(modes, 'available', False))
        fragments = []
        for key, label in (('single', 'ОДИН АГЕНТ'), ('multi', 'WORKFLOW'), ('ultra', 'PRO')):
            if key != 'single' and not available:
                continue
            def click(mouse_event, key=key):
                from prompt_toolkit.mouse_events import MouseEventType
                if mouse_event.event_type == MouseEventType.MOUSE_UP and not self.state.busy and self.pending is None:
                    try:
                        self.modes.set_mode(key)
                        self.ui.mode = self.modes.mode
                        from .ultra_lanes import mode_changed
                        mode_changed(self)
                    except (ValueError, AttributeError) as exc:
                        self.notice(str(exc))
                return None
            if fragments:
                fragments.append(('', ' '))
            fragments.append(('class:segment.on' if key == current else 'class:segment.off', ' ' + label + ' ', click))
        from .extreme import badge as extreme_badge
        from .rage import badge as rage_badge
        from .secure import badge as secure_badge

        def modes_menu(mouse_event):
            # 3.12 «больше интерактивности»: a click on a mode pill (or on «◇ режимы») opens /settings, whose first
            # lines switch SECURE, SECURE PRO, EXTREME and RAGE
            from prompt_toolkit.mouse_events import MouseEventType
            if mouse_event.event_type == MouseEventType.MOUSE_UP and self.pending is None:
                from .settings_ui import open_settings
                if self.picker is not None:
                    self.close_theme_picker()
                open_settings(self)
            return None
        lit = False
        for badge, style in ((secure_badge(self), 'class:secure.pill'), (extreme_badge(self), 'class:extreme.pill'),
                             (rage_badge(self), 'class:rage.pill')):
            if badge:
                fragments += [('', '  '), (style, badge, modes_menu)]
                lit = True
        if not lit:
            fragments += [('', '  '), ('class:mode.hint', '◇ режимы', modes_menu)]
        return fragments

    def footer_right(self):
        """What helps right now: how to stop while working, else what changed (/diff), else the keys."""
        if self.state.busy:
            return 'Ctrl-C — стоп · Enter — в очередь'
        summary = getattr(self, '_diff_summary', None)
        if summary:
            files, added, removed = summary
            return '/diff +%d −%d · %s' % (added, removed, _files(files))
        return 'Esc Esc — откат · / — команды'

    def _footer_plan(self):
        """(left fragments, right fragments, width, used); the right part goes first when the row is short."""
        width = max(1, (self.app.output.get_size().columns if hasattr(self, 'app') else 80) - 1)
        left = self.footer_left()
        used = sum(cells(fragment[1]) for fragment in left)
        if used > width:                               # a narrow terminal: the segments go first
            left = left[:len(left) - len(self.mode_segments())]
            used = sum(cells(fragment[1]) for fragment in left)
        text = self.footer_right()
        right = []
        if cells(text) + 2 <= width - used:
            import re
            # «/diff +12 −3 · 2 файла»: the command, the added and the removed lines each in their colour.
            for piece in re.split(r'(/\w+|/(?= )|\+\d+|−\d+|Esc Esc|Ctrl-C|Enter)', text):
                if piece:
                    item = ('class:footer.key' if piece.startswith('/') or piece in ('Esc Esc', 'Ctrl-C', 'Enter') else
                            'class:footer.add' if re.fullmatch(r'\+\d+', piece) else
                            'class:footer.del' if re.fullmatch(r'−\d+', piece) else 'class:mode.hint', piece)
                    handler = self._footer_click(piece)
                    right.append(item + (handler,) if handler is not None else item)
            right.append(('class:mode.hint', ' '))
        return left, right, width, used

    def _footer_click(self, piece):
        """The footer's hints are buttons too (3.12): / — the command list, Esc Esc — back to an earlier message,
        /diff — what changed, Ctrl-C — stop."""
        def run(action):
            def click(mouse_event):
                from prompt_toolkit.mouse_events import MouseEventType
                if mouse_event.event_type == MouseEventType.MOUSE_UP and self.pending is None:
                    action()
                    self.app.invalidate()
                return None
            return click
        if piece == '/':
            def commands():
                if not self.editor.text:
                    self.editor.buffer.insert_text('/')
                    self.editor.buffer.start_completion(select_first=False)
                self.app.layout.focus(self.editor)
            return run(commands)
        if piece == 'Esc Esc':
            def rewind():
                if not self.state.busy:
                    from .rewind import open_rewind
                    open_rewind(self)
            return run(rewind)
        if piece == '/diff':
            return run(lambda: self.submit('/diff'))
        if piece == 'Ctrl-C':
            return run(self.cancel)
        return None

    def footer_height(self):
        return 1

    def footer_fragments(self):
        left, right, width, used = self._footer_plan()
        right_cells = sum(cells(fragment[1]) for fragment in right)
        return left + [('', ' ' * max(0, width - used - right_cells))] + right

    def refresh_diff_summary(self):
        """Count what changed since the last commit, off the interface thread; the footer shows it."""
        import threading

        def work():
            try:
                from .changes_view import Repository
                rows, _ = Repository(self.project).changes()
                added = sum(int(r['added']) for r in rows if (r['added'] or '').isdigit())
                removed = sum(int(r['removed']) for r in rows if (r['removed'] or '').isdigit())
                value = (len(rows), added, removed) if rows else None
            except Exception:  # noqa: BLE001 - not a git repository, or git is missing
                value = None
            self._diff_summary = value
            dispatch = getattr(self, '_dispatch', None)
            if callable(dispatch) and hasattr(self, 'app'):
                dispatch(self.app.invalidate)
        threading.Thread(target=work, name='unicore-diff-summary', daemon=True).start()

    def extras_parts(self):
        """Status pieces that have no fixed place on the screen; shown above the bottom line only when present.
        Short words here; the full technical status is in /status."""
        from .status_view import office_summary
        parts = []
        from .permission_ui import badge
        detail = self.mode_badge()[1] if badge(self) is None else ''      # the pill already names a laddered mode
        if detail:
            parts.append(detail)             # which files YOLO covers, or which launch flags allow actions
        attachment = getattr(self, 'pending_file_attachment', None)
        if attachment is not None:
            parts.append('Файл RAM · ' + attachment.relative + ':' + str(attachment.start) + '-' + str(attachment.end) + ' · @+Tab')
        if not getattr(self, 'claude_selected', False):
            ui = getattr(self, 'ui', None)
            pieces = getattr(ui, 'status_parts', None)
            for kind, text in (pieces() if callable(pieces) else []):
                if kind in ('policy', 'limitation', 'scope') and text:
                    parts.append(clean(text))
            office = office_summary(ui) if ui is not None else ''
            lanes = getattr(self, '_lanes_shown', None)
            if office and not (callable(lanes) and lanes()):      # the lanes and the ОФИС band say it already
                from . import agents_ui
                parts.append(office + (' · ↓ — посмотреть исполнителей' if agents_ui.available(self) else ' · /status'))
        # Background commands: their own row under the bottom line (background_ui.py), each a button.
        if getattr(self, 'pending_import', None) is not None:
            parts.append('Контекст ждёт задачи')
        if self.__dict__.get('pending_btw'):
            parts.append('Разговор /btw войдёт в ваше следующее сообщение')
        return parts

    def status_summary(self):
        """The plain-words head of /status; the technical line follows it."""
        from .status_view import EFFORT, mode_word, office_summary
        if getattr(self, 'claude_selected', False):
            return ''
        badge, detail, _ = self.mode_badge()
        if detail.startswith(badge + ': '):
            detail = detail[len(badge) + 2:]          # «ОБЫЧНЫЙ (каждая правка…)», not the name twice
        ui = getattr(self, 'ui', None)
        word = mode_word(clean(str(getattr(ui, 'mode', '') or '')), getattr(ui, 'managed_office', False))
        if getattr(getattr(self, 'modes', None), 'ultra', False) and word.endswith('Workflow'):
            word = word[:-len('Workflow')] + 'Pro'     # the same name as the PRO segment at the bottom
        words = [badge + (' (' + detail + ')' if detail else ''), 'режим: ' + word if word else '', EFFORT]
        office = office_summary(ui) if ui is not None else ''
        from .context_meter import reading, sentence
        agent = getattr(self, 'agent', None)
        context = ''
        if agent is not None:
            value = reading(agent)
            context = '\nКонтекст: ' + sentence(value) + (' · автосжатие при ' + str(value['threshold']) + '%'
                                                         if value['threshold'] is not None else ' · автосжатие выключено')
        return ('Сейчас: ' + ' · '.join(word for word in words if word) + ('\n' + office if office else '') + context
                + self.status_details())

    SOURCE_WORDS = {'Host · published metadata': 'HOST, проверенный профиль',
                    'General · compatible': 'совместимый сервер (OpenAI-формат)',
                    'Legacy · unclassified': 'подключена без профиля'}

    def status_details(self):
        """The rest of /status in plain words: no internal names (multi, Ask, Legacy, unclassified) — the head
        already says the mode and the permissions; here only what is not said there."""
        ui = getattr(self, 'ui', None)
        pieces = getattr(ui, 'status_parts', None)
        rows = []
        for kind, text in (pieces() if callable(pieces) else []):
            text = clean(str(text or ''))
            if not text or kind in ('mode', 'effort', 'autonomy'):
                continue
            if kind == 'source':
                rows.append('Модель: ' + self.SOURCE_WORDS.get(text, text))
            elif kind == 'phase':
                rows.append('Этап: ' + text)
            elif kind == 'swarm':
                children = getattr(ui, 'children', {}) or {}
                if children:
                    rows.append(text.replace('Рой: ', 'Помощники: '))
            else:
                rows.append(text)
        return ('\n' + '\n'.join(rows) if rows else '') + '\n'

    def extras_text(self):
        import textwrap
        parts = self.extras_parts()
        if not parts:
            return ''
        width = max(1, (self.app.output.get_size().columns if hasattr(self, 'app') else 80) - 2)
        text = ' · '.join(parts)
        if cells(text) > width and text.endswith(' · /status'):
            text = text[:-len(' · /status')]            # the pointer to details is the first thing to go
        return textwrap.fill(text, width=width, break_long_words=False, break_on_hyphens=False)

    def extras_height(self):
        rows = self.app.output.get_size().rows if hasattr(self, 'app') else 24
        text = self.extras_text()
        return min(max(1, rows - 12), len(text.splitlines())) if text else 0

    def extras_fragments(self):
        import re
        fragments = [('', ' ')]
        for piece in re.split(r'( · |\n)', self.extras_text()):
            if piece == '\n':
                fragments += [('', '\n ')]
            elif piece == ' · ':
                fragments.append(('class:status.sep', piece))
            elif piece.startswith(('Workflow', 'Проверка снимка', 'Интеграция недоступна', 'Файл RAM', 'Разрешения:', 'файлов:', 'разрешено путей:')):
                fragments.append(('class:status.strong', piece))
            else:
                fragments.append(('', piece))
        return fragments


def _queued(tui):
    from .message_queue import pending
    count = pending(tui)
    return (' · в очереди: %d (↑ — вернуть)' % count) if count else ''


PERMISSION_WORDS = {'default': 'правки и команды — с вопросом', 'yolo': 'правки — без вопросов',
                    'yolo_plus': 'правки и команды — без вопросов', 'plan': 'только чтение'}


def _files(count):
    if count % 10 == 1 and count % 100 != 11:
        return '%d файл' % count
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return '%d файла' % count
    return '%d файлов' % count
