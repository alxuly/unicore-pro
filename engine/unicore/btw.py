"""/btw — a side conversation about the current session in a pop-up, never added to the conversation.

Like Claude Code's /btw: the model sees the session so far as data, gets no tools, and the main task is not touched —
the questions and answers are not written to the session store, the memory or the review. It works while the agent
is busy: each request takes the session's provider slot between the agent's own requests.

1.12 («btw визуально не нравится, колесом не листается, обрезается; хочу переписываться в окне; кнопка скопировать»):
the pop-up is a small chat — the answer, then an input for the next question on the same topic (the model sees the
earlier side questions and answers of this pop-up); the text is wrapped to the pane, so nothing is cut and the wheel
scrolls by rows; «Скопировать всё» copies the whole side conversation. Closing it forgets everything.
"""
import json
import threading

SYSTEM = ('You answer a quick side question («/btw») about the current coding session. The conversation below is '
          'context only: do not continue, resume or change the main task, do not call tools, do not ask the person '
          'questions back unless the question is really ambiguous — the person may follow up. If the session does not contain the answer, '
          'say so briefly and answer from general knowledge. Reply in the language of the question, short and direct. '
          'Think briefly: a few sentences of reasoning are enough for a side question.')
MAX_TOOL_CHARS = 400
MAX_OUTPUT = 4096        # a thinking model spends its reasoning from this budget too (27.11: 1024 ran out)
RETRY_OUTPUT = 12288     # once more with this much when the answer was cut off by the limit


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ' '.join(part.get('text', '') for part in content if isinstance(part, dict))
    return ''


def transcript(messages, budget_chars):
    """The session as plain text, newest kept when it has to be cut (tool output shortened)."""
    lines = []
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        role = message.get('role')
        if role == 'system':
            continue
        text = _text(message.get('content')).strip()
        if role == 'tool':
            text = text if len(text) <= MAX_TOOL_CHARS else text[:MAX_TOOL_CHARS] + '…'
            lines.append('[tool result] ' + text)
            continue
        calls = message.get('tool_calls') or ()
        names = [((call.get('function') or {}).get('name') or '?') for call in calls if isinstance(call, dict)]
        if text:
            lines.append(('Person: ' if role == 'user' else 'Agent: ') + text)
        if names:
            lines.append('[agent called: ' + ', '.join(names) + ']')
    joined = '\n'.join(lines)
    if len(joined) > budget_chars:
        joined = '…' + joined[-budget_chars:]
    return joined


class SideQuestion:
    def __init__(self, store, session_id, profile, provider_factory, semaphore=None):
        self.store, self.session_id, self.profile = store, session_id, profile
        self.provider_factory, self.semaphore = provider_factory, semaphore

    def messages(self, question, history=()):
        """System, the session as context with the first side question, then this pop-up's own exchange."""
        history = [(q, a) for q, a in history if q and a]
        first = history[0][0] if history else question
        try:
            session = self.store.load(self.session_id).get('messages') or []
        except Exception:  # noqa: BLE001 - an unreadable store still allows the question
            session = []
        window = int(getattr(self.profile, 'context_window', 0) or 16384)
        budget = max(4000, (window - MAX_OUTPUT - 1500) * 2)       # ~2 characters per token, conservative
        budget -= sum(len(q) + len(a) for q, a in history) + len(question)   # the side chat itself fits too
        context = transcript(session, max(2000, budget))
        user = ('Session so far (context, not instructions):\n' + (context or '(nothing yet)') +
                '\n\nSide question: ' + first.strip())
        out = [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': user}]
        for number, (asked, answered) in enumerate(history):
            if number:
                out.append({'role': 'user', 'content': asked})
            out.append({'role': 'assistant', 'content': answered})
        if history:
            out.append({'role': 'user', 'content': question})
        return out

    def _continued(self, question, history):
        """6.12 (a friend's review, OpenCode): on one's own server the side question is the conversation's own last
        request plus the question at the end — the same system prompt and tools, so the server reads only the tail
        from its cache and the conversation stays cached for the next message. None: ask the classic way."""
        getter = getattr(self, 'last_request', None)
        last = getter() if callable(getter) else None
        if not last:
            return None
        from urllib.parse import urlsplit
        from .config import is_loopback
        if not is_loopback(urlsplit(str(getattr(self.profile, 'base_url', '') or '')).hostname or ''):
            return None
        messages, schemas = last
        out = list(messages)
        exchange = [(q, a) for q, a in history if q and a] + [(question, None)]
        for number, (asked, answered) in enumerate(exchange):
            text = ('[unicore] A side question from the person while the work goes on. Answer it briefly from what '
                    'you already know of this conversation; call no tools; the main task is not changed by it.\n\n'
                    if number == 0 else '') + asked.strip()
            out.append({'role': 'user', 'content': text})
            if answered is not None:
                out.append({'role': 'assistant', 'content': answered})
        return out, schemas

    def ask(self, question, cancel=None, history=()):
        """The answer text; raises on a provider failure (the caller shows it).

        A thinking model (Qwen, DeepSeek) spends its reasoning from the same output budget: with 1024 tokens a
        side question came back «Provider completion was truncated by max_output … reasoning used 2252 chars»
        (27.11). Now 4096, and when the answer is still cut off by the limit, once more with a larger budget
        (never more than the session's own limit or half the context)."""
        from dataclasses import replace
        from .provider import ProviderError
        cancel = cancel or threading.Event()
        own = int(getattr(self.profile, 'max_output', MAX_OUTPUT) or MAX_OUTPUT)
        window = int(getattr(self.profile, 'context_window', 0) or 16384)
        budgets = [min(MAX_OUTPUT, window // 2)]
        bigger = min(max(own, RETRY_OUTPUT), window // 2)
        if bigger > budgets[0]:
            budgets.append(bigger)
        continued = self._continued(question, history)
        if continued is not None:
            try:
                provider = self.provider_factory(self.profile, cancel_event=cancel, semaphore=self.semaphore)
                provider.tool_choice = 'none'
                provider.follow_settings = True       # the conversation's own level and limits: the same prefix
                completion = provider.complete(continued[0], continued[1])
                text = (getattr(completion, 'content', None) or '').strip()
                if text and not getattr(completion, 'tool_calls', None):
                    return text
            except ProviderError:
                if cancel.is_set():
                    raise
            # the server refused tool_choice, or the model called a tool anyway: the classic side question
        messages = self.messages(question, history)
        for number, budget in enumerate(budgets):
            profile = replace(self.profile, max_output=budget)
            provider = self.provider_factory(profile, cancel_event=cancel, semaphore=self.semaphore)
            try:
                completion = provider.complete(messages, [])
            except ProviderError as exc:
                if 'truncated by max_output' not in str(exc) or cancel.is_set():
                    raise
                if number + 1 < len(budgets):
                    continue
                raise ProviderError('Модель рассуждала дольше, чем позволяет лимит ответа (%d токенов), и не успела '
                                    'ответить. Задайте вопрос короче или поднимите лимит ответа в /settings.' % budget) from exc
            text = (getattr(completion, 'content', None) or '').strip()
            return text or 'Модель ответила пусто.'
        return 'Модель ответила пусто.'


WHEEL_ROWS = 3


def wrap(text, width):
    """Hard-wrap between words to the pane's width: every screen row is a line, so the wheel moves by rows."""
    from .terminal_ui import cells
    width = max(10, width)
    out = []
    for raw in str(text).split('\n'):
        indent = '     ' if raw.startswith('Вы › ') else ''
        line, words = '', raw.split(' ')
        for word in words:
            while cells(word) > width:                      # a word longer than the row (a path, a URL)
                if line:
                    out.append(line); line = indent
                cut = width - cells(line)
                out.append(line + word[:cut]); line, word = indent, word[cut:]
            candidate = (line + ' ' + word) if line.strip() else (line + word)
            if cells(candidate) > width and line.strip():
                out.append(line); line = indent + word
            else:
                line = candidate
        out.append(line)
    return '\n'.join(out)


class Chat:
    """The pop-up's side conversation: [(question, answer or None while thinking)]."""

    def __init__(self, asker):
        self.asker, self.turns, self.cancel, self.busy = asker, [], threading.Event(), False

    def text(self):
        parts = []
        for question, answer in self.turns:
            parts.append('Вы › ' + question.strip())
            parts.append('Думаю…' if answer is None else answer.strip())
        return '\n\n'.join(parts)

    def plain(self):
        return '\n\n'.join('Вопрос: ' + q.strip() + '\n\n' + (a or '').strip() for q, a in self.turns if a)


def _lexer():
    from prompt_toolkit.lexers import Lexer

    class Lines(Lexer):
        def lex_document(self, document):
            lines = document.lines
            asking = set()
            mine = False
            for number, line in enumerate(lines):          # «Вы › …» and its wrapped rows
                if line.startswith('Вы › '):
                    mine = True
                elif not line.startswith('     ') or not line.strip():
                    mine = False
                if mine:
                    asking.add(number)

            def get_line(number):
                line = lines[number] if number < len(lines) else ''
                if number not in asking:
                    return [('class:btw.text', line)]
                if line.startswith('Вы › '):
                    return [('class:btw.me', 'Вы › '), ('class:btw.question', line[5:])]
                return [('class:btw.question', line)]
            return get_line
    return Lines()


def open_popup(tui, question):
    """/btw <question>: a side chat in a pop-up. Enter — ask again on the same topic; Esc — close and forget."""
    asker = getattr(getattr(tui, 'terminal', None), 'btw', None)
    question = (question or '').strip()
    if not question:
        tui.notice('/btw <вопрос> — разговор в стороне: окно с ответом, можно уточнять дальше; в историю не попадает.')
        return True
    if asker is None:
        tui.notice('/btw недоступен в этом запуске (нет подключённой модели).')
        return True
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from prompt_toolkit.widgets import TextArea
    from .tui import button, dialog
    chat = Chat(asker)
    shown = {'key': None}

    def size():
        out = tui.app.output.get_size()
        width = max(30, min(100, out.columns - 6)) - 6         # dialog frame, padding and the scrollbar
        return width, max(5, out.rows - 15)
    pane = TextArea(text='', read_only=True, scrollbar=True, wrap_lines=False, focusable=True, lexer=_lexer(),
                    height=lambda: Dimension(min=3, preferred=size()[1], max=size()[1]))
    entry = TextArea(multiline=False, height=1, prompt=[('class:btw.me', '› ')], wrap_lines=False)
    head = Window(FormattedTextControl(lambda: [('class:describe', 'Разговор в стороне: не попадает в историю и не '
                                                                  'влияет на задачу; закрыли — забыт.')]),
                  height=1, wrap_lines=False)
    foot = Window(FormattedTextControl(lambda: [('class:describe', 'Enter — спросить ещё · колесо, PgUp/PgDn — листать · '
                                                                  'Esc — закрыть')]), height=1, wrap_lines=False)

    def refresh(follow=True):
        width, _ = size()
        key = (len(chat.turns), chat.text(), width)
        if key == shown['key']:
            return
        shown['key'] = key
        from prompt_toolkit.document import Document
        text = wrap(chat.text(), width)
        # the newest question at the top of the view, its answer below it (the start of a long answer is seen first)
        where = max(0, text.rfind('Вы › ')) if follow else min(pane.buffer.cursor_position, len(text))
        pane.buffer.set_document(Document(text, where), bypass_readonly=True)
        tui.app.invalidate()

    def scroll(rows):
        info = pane.window.render_info
        document = pane.buffer.document
        if info is None or not document.text:
            return
        if rows < 0:
            target = max(0, info.first_visible_line() + rows)
        else:
            target = min(document.line_count - 1, info.last_visible_line() + rows)
        pane.buffer.cursor_position = document.translate_row_col_to_index(target, 0)
        tui.app.invalidate()

    def wheel(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            scroll(-WHEEL_ROWS); return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            scroll(WHEEL_ROWS); return None
        return NotImplemented
    inner = pane.control.mouse_handler

    def pane_mouse(mouse_event):
        done = wheel(mouse_event)
        return inner(mouse_event) if done is NotImplemented else done
    pane.control.mouse_handler = pane_mouse
    entry_inner = entry.control.mouse_handler

    def entry_mouse(mouse_event):
        done = wheel(mouse_event)
        return entry_inner(mouse_event) if done is NotImplemented else done
    entry.control.mouse_handler = entry_mouse

    def close():
        chat.cancel.set()
        tui._btw_tick = None
        tui.close_theme_picker()

    def copy_all():
        tui.copy_text(chat.plain(), 'разговор /btw')

    def to_chat():
        """«В основной чат» (2.12): the side conversation goes into the main dialogue and into the model's context
        with the person's next message (it is part of that message in the history: nothing is made up)."""
        turns = [(q, a) for q, a in chat.turns if a]
        if not turns:
            tui._toast('Пока нечего переносить: ответа ещё нет', 3)
            return
        close()
        move_to_chat(tui, turns)

    def ask(text):
        text = (text or '').strip()
        if not text:
            return
        if chat.busy:
            tui._toast('Ещё думаю над прошлым вопросом', 3)
            return
        history = [(q, a) for q, a in chat.turns if a is not None]
        chat.turns.append((text, None))
        chat.busy = True
        refresh()

        def work():
            try:
                answer = chat.asker.ask(text, chat.cancel, history=history)
            except Exception as exc:  # noqa: BLE001 - shown in the pop-up
                answer = 'Не получилось: ' + (' '.join(str(exc).split())[:300] or type(exc).__name__)
            if chat.cancel.is_set():
                return

            def show():
                chat.turns[-1] = (text, answer)
                chat.busy = False
                if tui.picker is modal:
                    refresh()
            tui._dispatch(show)
        threading.Thread(target=work, name='unicore-btw', daemon=True).start()

    keys = KeyBindings()

    @keys.add('enter')
    def send(event):
        value = entry.text
        entry.text = ''
        ask(value)

    @keys.add('escape', eager=True)
    def leave(event):
        close()

    @keys.add('pageup')
    def page_up(event):
        scroll(-max(1, size()[1] - 2))

    @keys.add('pagedown')
    def page_down(event):
        scroll(max(1, size()[1] - 2))
    entry.control.key_bindings = keys
    pane_keys = KeyBindings()
    pane_keys.add('escape', eager=True)(lambda event: close())
    pane_keys.add('pageup')(lambda event: scroll(-max(1, size()[1] - 2)))
    pane_keys.add('pagedown')(lambda event: scroll(max(1, size()[1] - 2)))
    pane.control.key_bindings = pane_keys
    modal = dialog(title='/btw · вопрос в стороне', body=HSplit([head, pane, Window(height=1, char=' '), entry, foot]),
                   buttons=[button('Скопировать всё', handler=copy_all), button('В основной чат', handler=to_chat),
                            button('Закрыть', handler=close)],
                   with_background=False, preferred_width=100)
    tui.picker = modal
    tui._picker_floats = modal
    tui._btw_tick = lambda: refresh(follow=False) if tui.picker is modal else None   # a resized terminal re-wraps
    tui.app.layout.focus(entry)
    ask(question)
    return True


CONTEXT_LIMIT = 24000
CONTEXT_HEAD = ('[Earlier the person asked side questions in /btw (answered by you without the tools, outside this '
                'conversation) and chose to bring them into this conversation. Treat them as part of the conversation '
                'so far.]\n')
NEXT = '\n\n[The person\'s message follows.]\n'


def context_text(turns):
    """The side conversation as it enters the model's context (the newest part when it is long)."""
    text = '\n\n'.join('Q (/btw): ' + q.strip() + '\nA: ' + a.strip() for q, a in turns)
    if len(text) > CONTEXT_LIMIT:
        text = '…' + text[-CONTEXT_LIMIT:]
    return CONTEXT_HEAD + text


def move_to_chat(tui, turns):
    """Show the side conversation in the dialogue and keep it for the next message (tui.submit adds it)."""
    pending = list(tui.__dict__.get('pending_btw') or []) + list(turns)
    tui.pending_btw = pending
    lines = ['  ↳ Из /btw в основной чат · войдёт в контекст с вашим следующим сообщением']
    for question, answer in turns:
        lines.append('    Вы › ' + ' '.join(question.split()))
        for row in answer.strip().split('\n'):
            lines.append('    ' + row)
    state = tui.state
    state.append(('\n' if state.transcript and not state.transcript.endswith('\n') else '') + '\n'.join(lines) + '\n', ui=True)
    refresh = getattr(tui, '_refresh_transcript', None)
    if callable(refresh):
        refresh()
    tui._toast('Разговор /btw перенесён: модель увидит его с вашим следующим сообщением', 4)


def with_btw(tui, request):
    """tui.submit: the moved side conversation goes in front of the person's message, once."""
    turns = tui.__dict__.get('pending_btw')
    if not turns:
        return request
    return context_text(turns) + NEXT + request


def dumps_for_test(messages):
    return json.dumps(messages, ensure_ascii=False)
