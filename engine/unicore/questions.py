"""The agent asks the person (5.12): `ask_user` — one to five questions, each with two to four choices, the person's
own answer and «Пропустить».

- The model calls it when the task cannot go on well without the person: a choice only they can make, missing
  information, two readings of the request that lead to different work. Not for permission (that is the approval
  card) and not for questions it can answer by reading the project.
- The full-screen terminal shows one question at a time (`QuestionsMixin`); unicore pro and the phone app get the
  same window through web_tui (lists, a field and buttons are serialized there), so all three ask alike.
- Office helpers ask through the same window (the coordinator passes ToolExecutor.ask_person on).
- Nobody to ask (headless run, schedule, bench, a person who closed the window): the model is told so and decides
  itself, saying what it assumed.
"""
import textwrap
import threading
import time

from .terminal_ui import clean

MAX_QUESTIONS = 5
MAX_OPTIONS = 4
WAIT_LIMIT = 30 * 60            # a question nobody answers ends after half an hour: the agent goes on by itself

_text = {'type': 'string', 'minLength': 1, 'maxLength': 300}
SCHEMA = {'type': 'function', 'function': {
    'name': 'ask_user',
    'description': (
        'Ask the person 1-5 short questions and wait for the answers, when the task cannot be done well without '
        'them: a choice only they can make (design, scope, which of two readings they mean), missing facts you '
        'cannot find in the project or with tools. Each question has 2-4 short options; the person may pick one '
        '(or several with multiple=true), write their own answer or skip. Do not ask for permission to act (the '
        'interface asks that itself), do not ask what you can find out by reading files, and do not ask more than '
        'once about the same thing. If nobody answers, decide yourself and say what you assumed.'),
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['questions'], 'properties': {
        'questions': {'type': 'array', 'minItems': 1, 'maxItems': MAX_QUESTIONS, 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['question', 'options'],
            'properties': {
                'question': {'type': 'string', 'minLength': 1, 'maxLength': 500},
                'header': {'type': 'string', 'minLength': 1, 'maxLength': 40},
                'options': {'type': 'array', 'minItems': 2, 'maxItems': MAX_OPTIONS, 'items': _text},
                'multiple': {'type': 'boolean'}}}}}}}}

NOBODY = ('Nobody can answer right now (no person at this window). Decide yourself with the most reasonable '
          'choice, continue, and state in your reply what you assumed.')
DECLINED = ('The person closed the questions without answering. Do not ask again: continue with the most '
            'reasonable choice and state what you assumed.')


def normalize(arguments):
    """Clean list of {question, header, options, multiple}; ValueError for what the schema could not catch."""
    questions = []
    for item in arguments.get('questions') or []:
        question = clean(str(item.get('question', ''))).strip()
        options = []
        for option in item.get('options') or []:
            option = clean(str(option)).strip()
            if option and option not in options:
                options.append(option)
        if not question or len(options) < 2:
            raise ValueError('each question needs text and at least two different options')
        questions.append({'question': question, 'header': clean(str(item.get('header') or '')).strip(),
                          'options': options[:MAX_OPTIONS], 'multiple': item.get('multiple') is True})
    if not 1 <= len(questions) <= MAX_QUESTIONS:
        raise ValueError('ask 1 to %d questions' % MAX_QUESTIONS)
    return questions


def ask(executor, arguments):
    """ToolExecutor handler: the answers as the model reads them."""
    from .tools import ToolError
    try:
        questions = normalize(arguments)
    except ValueError as exc:
        raise ToolError('invalid_arguments', str(exc)) from None
    person = getattr(executor, 'ask_person', None)
    if not callable(person):
        return {'answered': False, 'note': NOBODY}
    try:
        answers = person(questions)
    except Exception:  # noqa: BLE001 - an interface failure must not end the task
        answers = None
    if executor.cancel_event.is_set():
        raise ToolError('cancelled', 'Tool execution cancelled')
    if answers is None:
        return {'answered': False, 'note': DECLINED}
    result = []
    for question, answer in zip(questions, answers):
        entry = {'question': question['question']}
        if not answer or (not answer.get('chosen') and not answer.get('own')):
            entry['skipped'] = True
        else:
            if answer.get('chosen'):
                entry['chosen'] = answer['chosen']
            if answer.get('own'):
                entry['own_answer'] = answer['own']
        result.append(entry)
    note = 'Use these answers. A skipped question: decide yourself and say what you assumed.'
    return {'answered': any(not item.get('skipped') for item in result), 'answers': result, 'note': note}


def summary(arguments, result):
    """One line for the step in the dialogue: the questions and what the person answered."""
    questions = [item.get('question', '') for item in (arguments or {}).get('questions') or [] if isinstance(item, dict)]
    head = questions[0] if len(questions) == 1 else '%d вопроса' % len(questions) if 2 <= len(questions) <= 4 else '%d вопросов' % len(questions)
    if not isinstance(result, dict):
        return head
    if not result.get('answered'):
        return head + ' — без ответа'
    parts = []
    for item in result.get('answers') or []:
        if item.get('skipped'):
            parts.append('—')
        else:
            parts.append(', '.join(list(item.get('chosen') or []) + ([item['own_answer']] if item.get('own_answer') else [])))
    return head + ' → ' + '; '.join(parts)


class QuestionsMixin:
    """The window of questions in the full-screen terminal (and, through web_tui, in unicore pro and the phone)."""

    def ask_questions(self, questions, *, timeout=WAIT_LIMIT):
        """Called from the agent's thread. A list of {chosen, own} per question, or None (closed, stopped, nobody)."""
        if self.terminal.cancel_event.is_set():
            return None
        request = {'done': threading.Event(), 'questions': questions, 'index': 0, 'answers': [None] * len(questions),
                   'dialog': None, 'shown': False, 'result': None}
        lock = getattr(self, '_questions_lock', None)
        if lock is None:
            lock = self._questions_lock = threading.Lock()
        with lock:                      # helpers of the office ask one after another, never two windows at once
            deadline = time.monotonic() + max(1, timeout)
            while True:                 # the person's own open window (settings, a list) is not taken away
                if self.terminal.cancel_event.is_set() or time.monotonic() >= deadline:
                    return None
                if self.picker is None and self.pending is None:
                    break
                time.sleep(.1)
            self._dispatch(lambda: self._questions_show(request))
            while not request['done'].wait(.1):
                if self.terminal.cancel_event.is_set() or time.monotonic() >= deadline:
                    self._dispatch(lambda: self._questions_finish(request, None))
                    request['done'].wait(2)
                    return None
                if request['shown'] and self.picker is not request['dialog']:
                    request['result'] = None          # closed by Esc or another window
                    request['done'].set()
            return request['result']

    # ---------------------------------------------------------------- the window (main thread)
    def _questions_show(self, request):
        from prompt_toolkit.layout import HSplit
        from prompt_toolkit.widgets import Label, RadioList, CheckboxList, TextArea
        from .tui import button, dialog
        if request['done'].is_set():
            return
        questions, index = request['questions'], request['index']
        question = questions[index]
        width = max(30, min(76, self.app.output.get_size().columns - 10))
        text = '\n'.join(textwrap.fill(line, width, break_on_hyphens=False) if line else '' for line in question['question'].split('\n'))
        values = [(option, option) for option in question['options']]
        choices = CheckboxList(values) if question['multiple'] else RadioList(values)
        previous = request['answers'][index] or {}
        if question['multiple']:
            choices.current_values = list(previous.get('chosen') or [])
        elif previous.get('chosen'):
            choices.current_value = previous['chosen'][0]
        else:
            choices.current_value = None          # nothing preselected: a plain Enter must not answer for the person
        own = TextArea(text=previous.get('own', ''), multiline=False, height=1, prompt='› ')
        last = index == len(questions) - 1
        buttons = [button('Ответить' if last else 'Далее', handler=lambda: self._questions_step(request, choices, own, 1)),
                   button('Пропустить', handler=lambda: self._questions_step(request, choices, own, 1, skip=True))]
        if index > 0:                    # the main answer first (the window's main button), «Назад» after it
            buttons.append(button('Назад', handler=lambda: self._questions_step(request, choices, own, -1)))
        buttons.append(button('Не отвечать', handler=lambda: self._questions_finish(request, None)))
        hint = 'Выберите ' + ('один или несколько' if question['multiple'] else 'вариант') + ' или напишите свой ответ.'
        body = HSplit([Label(text), Label(''), choices, Label(''), Label('Свой ответ (необязательно):'), own,
                       Label(''), Label(hint)])
        title = (question['header'] or 'Агент спрашивает') + ('' if len(questions) == 1 else ' · %d из %d' % (index + 1, len(questions)))
        if self.picker is not None and self.picker is not request['dialog']:
            self.close_theme_picker()
        request['dialog'] = self.picker = dialog(title=title, body=body, buttons=buttons, with_background=False,
                                                 preferred_width=84)
        self._questions_open = request
        request['shown'] = True
        try:
            self.app.layout.focus(choices)
        except ValueError:
            pass
        announce = getattr(self, 'attention', None)
        if callable(announce) and index == 0:
            try:
                announce('Агент спрашивает')       # the bell / notification the approval card uses, when present
            except Exception:  # noqa: BLE001
                pass
        self.app.invalidate()

    def _questions_step(self, request, choices, own, step, skip=False):
        index = request['index']
        question = request['questions'][index]
        if skip:
            request['answers'][index] = None
        else:
            if question['multiple']:
                chosen = [value for value in choices.current_values]
            else:
                chosen = [choices.current_value] if choices.current_value else []
            typed = clean(own.text).strip()[:2000]
            if step > 0 and not chosen and not typed:
                self.notice('Выберите вариант, напишите свой ответ или нажмите «Пропустить».')
                return
            request['answers'][index] = {'chosen': chosen, 'own': typed}
        request['index'] = index + step
        if request['index'] >= len(request['questions']):
            self._questions_finish(request, request['answers'])
            return
        request['index'] = max(0, request['index'])
        self._questions_show(request)

    def _questions_finish(self, request, answers):
        if request['done'].is_set():
            return
        request['result'] = answers
        if self.picker is request['dialog'] and self.picker is not None:
            self.picker = None
            try:
                self.close_theme_picker()
            except Exception:  # noqa: BLE001
                pass
        self._questions_open = None
        request['done'].set()
        try:
            self.app.invalidate()
        except Exception:  # noqa: BLE001
            pass

    def questions_typed(self, text):
        """unicore pro / the phone: text sent from the main field while a question is open answers it."""
        request = getattr(self, '_questions_open', None)
        if not request or request['done'].is_set() or self.picker is not request['dialog']:
            return False
        index = request['index']
        request['answers'][index] = {'chosen': [], 'own': clean(text).strip()[:2000]}
        request['index'] = index + 1
        if request['index'] >= len(request['questions']):
            self._questions_finish(request, request['answers'])
        else:
            self._questions_show(request)
        return True
