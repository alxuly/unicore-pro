"""The approval card: the question takes the place of the input box instead of covering the dialogue.

What the action does in plain words (a diff for edits), then the answers:
  Y  Разрешить · A  Разрешать до конца сессии (edits, or this exact command) ·
  R  Всегда так (commands: saves a personal «allow» rule, permission_rules.suggest) · N  Отказать ·
  E  Отказать и объяснить (the input comes back: the explanation goes to the agent next, through the queue).
The exact arguments are one key away (D); for actions without a plain summary they are shown at once.
The safety rules stay those of the dialog it replaces: focus starts on «Отказать», keys typed in the first
0.7 s are ignored, and an answer counts only after the card was fully on screen (tui.approval_rendered).
"""
import json

PLAIN = ('write_file', 'edit_file', 'multi_edit', 'run_command', 'start_command', 'web_fetch', 'web_search')


def text(tui, request, details=False):
    from .tool_labels import approval_summary
    summary = approval_summary(request['name'], request['preview'], tui._current_for_preview(request))
    if details or request['name'] not in PLAIN:
        summary += '\n\n─ все аргументы · ' + request['name'] + ' ─\n' + request['preview']
    return summary


def head(tui):
    request = tui.pending
    if request is None:
        return []
    try:
        args = json.loads(request['preview'])
    except ValueError:
        args = {}
    name = request['name']
    what = {'write_file': 'Разрешить запись файла?', 'edit_file': 'Разрешить правку?', 'multi_edit': 'Разрешить правку?',
            'run_command': 'Разрешить команду?', 'start_command': 'Разрешить фоновую команду?',
            'web_fetch': 'Разрешить загрузку из интернета?', 'web_search': 'Разрешить поиск в интернете?'}.get(name, 'Разрешить действие?')
    target = args.get('path') if isinstance(args, dict) and isinstance(args.get('path'), str) else ''
    if not target and isinstance(args, dict) and isinstance(args.get('argv'), list):
        target = ' '.join(map(str, args['argv']))[:90]
    fragments = [('class:approval.title', ' ' + what + ' ')]
    if target:
        fragments += [('', '  '), ('class:approval.target', target)]
    if name in ('write_file', 'edit_file', 'multi_edit'):
        fragments += [('class:hint', '   можно откатить: Esc Esc')]
    return fragments


def _arguments(request):
    try:
        args = json.loads(request['preview'])
    except (ValueError, KeyError, TypeError):
        return {}
    return args if isinstance(args, dict) else {}


def _rules(tui):
    return getattr(getattr(tui, 'terminal', None), 'permission_rules', None)


def _asked_by_rule(tui, request):
    """True when an «ask» rule makes this action ask: then «до конца сессии» and «всегда» would not hold."""
    rules = _rules(tui)
    if rules is None:
        return False
    kind = 'command' if request['name'] in ('run_command', 'start_command') else (
        'write' if request['name'] in ('write_file', 'edit_file', 'multi_edit') else None)
    try:
        verdict = rules.decide(request['name'], kind, _arguments(request))
    except Exception:  # noqa: BLE001 - a broken rules file must not break the card
        return False
    return verdict is not None and verdict.action == 'ask'


def always_offered(tui):
    request = tui.pending
    from .permission_ui import ladder
    return (request is not None and ladder(tui) is not None and request['name'] in (
        'write_file', 'edit_file', 'multi_edit', 'run_command', 'start_command') and not _asked_by_rule(tui, request))


def rule_offered(tui):
    request = tui.pending
    return (request is not None and _rules(tui) is not None and request['name'] in ('run_command', 'start_command')
            and isinstance(_arguments(request).get('argv'), list) and bool(_arguments(request)['argv'])
            and not _asked_by_rule(tui, request))


def answer_rule(tui):
    """«Всегда так»: allow now and save a personal rule, so this kind of command no longer asks."""
    request = tui.pending
    rules = _rules(tui)
    if request is None or rules is None or not rule_offered(tui):
        return
    from .permission_rules import suggest
    rule = suggest(_arguments(request)['argv'])
    saved = None
    try:
        saved = rules.add('allow', rule) if rule else None
    except ValueError as exc:
        tui._toast('Правило не сохранено: ' + str(exc)[:120], 8)
    tui.answer(True)
    if saved:
        tui._toast('Всегда без вопросов: ' + saved + ' · /rules — список и отмена', 8)


def answer_always(tui):
    request = tui.pending
    from .permission_ui import ladder
    current = ladder(tui)
    if request is None or current is None or not always_offered(tui):
        return
    try:
        args = json.loads(request['preview'])
    except ValueError:
        args = {}
    phrase = current.allow_for_session(request['name'], args)
    tui.answer(True)
    if phrase and request.get('allowed'):
        tui._toast('Разрешено: ' + phrase, 6)


def answer_explain(tui):
    if tui.pending is None:
        return
    tui.answer(False)
    tui._toast('Отказано. Напишите, почему или как сделать иначе — сообщение уйдёт агенту следом.', 8)
    tui.focus_input()


def toggle_details(tui):
    request = tui.pending
    if request is None:
        return
    request['details'] = not request.get('details', False)
    tui.approval_text.text = text(tui, request, request['details'])
    tui.app.invalidate()


def build(tui):
    from prompt_toolkit.layout import HSplit, VSplit, Window, ConditionalContainer
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.widgets import Frame
    from .tui import button
    tui.allow_button = button('Y  Разрешить', handler=lambda: tui.answer(True))
    tui.always_button = button('A  Разрешать до конца сессии', handler=lambda: answer_always(tui))
    tui.rule_button = button('R  Всегда так', handler=lambda: answer_rule(tui))
    tui.deny_button = button('N  Отказать', handler=lambda: tui.answer(False))
    tui.explain_button = button('E  Отказать и объяснить', handler=lambda: answer_explain(tui))
    rows = lambda: Dimension.exact(max(3, min(14, tui.approval_text.document.line_count)))    # no empty rows under a short diff
    tui.approval_text.window.height = rows
    always = ConditionalContainer(tui.always_button, filter=Condition(lambda: always_offered(tui)))
    forever = ConditionalContainer(tui.rule_button, filter=Condition(lambda: rule_offered(tui)))
    wide = VSplit([tui.allow_button, always, forever, tui.deny_button, tui.explain_button, Window()], padding=1)
    # Under ~100 columns (116 with «Всегда так») the answers do not fit in one row (prompt_toolkit then shows «Window too small»
    # instead of the card): two rows, shorter labels.
    narrow = HSplit([VSplit([tui.allow_button, always, forever, Window()], padding=1),
                     VSplit([tui.deny_button, tui.explain_button, Window()], padding=1)])

    def columns():
        return tui.app.output.get_size().columns if hasattr(tui, 'app') else 120

    def pick():
        small = columns() < (116 if rule_offered(tui) else 100)
        for widget, full, short in ((tui.always_button, 'A  Разрешать до конца сессии', 'A  До конца сессии'),
                                    (tui.explain_button, 'E  Отказать и объяснить', 'E  Отказать, объяснить')):
            label = short if small else full
            if widget.text != label:
                widget.text = label
                widget.width = widget.window.width = len(label) + 4
        return narrow if small else wide
    from prompt_toolkit.layout import DynamicContainer
    buttons = DynamicContainer(pick)
    hint = Window(FormattedTextControl([('class:hint', 'D — все аргументы · Tab — листать · Esc — отказать')]),
                  height=1, wrap_lines=False)
    head_row = Window(FormattedTextControl(lambda: head(tui)), height=1)
    return Frame(HSplit([head_row, tui.approval_text, buttons, hint]),
                 style='class:approval.card')
