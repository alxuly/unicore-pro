"""Auto-office: unicore itself starts the ultra workflow for requests that are clearly parallel.

Some models never call delegate_tasks, whatever the workflow note and the turn hint say. In ultra mode, with
`/ultra auto on` (the default), the first model call of a turn is replaced by a deterministic split when the
person's own words enumerate three or more independent deliverables (file names, a numbered list, a list after a
colon) together with a signal of independence («независимых», «каждый», «own tests»…). The split becomes an
ordinary assistant message with delegate_tasks calls: the engine journals it as the turn's first step and runs
the calls through the same path as a model's (approvals, held tools, auto-edit, journal). The model then sees the
lanes' results and continues: inspect, verify, integrate, shared files, report.

Unsure classification does nothing: the model decides as before. Only plain ultra (no Office helper routes).
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from .provider import Completion, ToolCall

STATE_FILE = 'ultra_router.json'
MIN_PARTS = 3
MAX_PARTS = 12            # ultra_workflow.DEFAULT_CHILDREN_PER_TURN
TASK_MARK = 'NEXT EXPLICIT USER TASK'

_CODE_EXT = ('py', 'pyi', 'ts', 'tsx', 'js', 'jsx', 'mjs', 'go', 'rs', 'java', 'kt', 'rb', 'php', 'c', 'cc', 'cpp',
             'h', 'hpp', 'cs', 'swift', 'scala', 'lua', 'sh', 'sql', 'vue', 'svelte', 'dart', 'ex', 'exs', 'zig')
_FILE = re.compile(r'(?<![\w/.-])((?:[\w-]+/)*[\w-]+\.(?:' + '|'.join(_CODE_EXT) + r'))(?![\w-])', re.IGNORECASE)
_SHARED_FILE = re.compile(r'(?<![\w/.-])((?:[\w-]+/)*[\w-]+\.(?:md|rst|txt|toml|cfg|ini|ya?ml|json))(?![\w-])',
                          re.IGNORECASE)
_TEST_NAME = re.compile(r'(^|/)(test_[\w-]+|[\w-]+_test|[\w-]+\.(test|spec)|conftest|__init__|setup)\.\w+$', re.I)
_ITEM = re.compile(r'^\s*(?:\d{1,2}[.)]|[-*•])\s+(.+?)\s*$', re.MULTILINE)
# Strong signal alone; a weak one («каждый», «each») only together with tests for each part.
_PARALLEL = re.compile(r'независим|параллельн|independent|parallel', re.IGNORECASE)
_EACH = re.compile(r'кажд|отдельн|собствен|сво(?:и|й|ими|ей)\s|\beach\b|separate|\bown\b', re.IGNORECASE)
_DELIVERABLE = re.compile(r'модул|компонент|сервис|утилит|пакет|библиотек|файл|класс|скрипт|'
                          r'module|component|service|package|librar|file|class|script|util', re.IGNORECASE)
_TESTS = re.compile(r'тест|test', re.IGNORECASE)
# Dependent steps, an explicit wish to work alone, or a question: never auto-route.
_NEGATIVE = re.compile(r'по\s+очереди|последовательн|(?<!\w)сначала|(?<!\w)затем|после\s+того|(?<!\w)завис[иья]|'
                       r'без\s+(?:офиса|исполнител|ультр)|сам\s+(?:напиши|сделай)|не\s+(?:зови|используй)\s+исполн|'
                       r'step\s+by\s+step|one\s+after\s+another|sequential|depends?\s+on|\bthen\b|'
                       r'without\s+(?:the\s+)?(?:office|executors|delegat)|do\s+it\s+yourself|by\s+yourself|'
                       r'объясни|что\s+такое|почему|explain|what\s+is|\bwhy\b', re.IGNORECASE)
_NUMBERS = {'три': 3, 'трёх': 3, 'трех': 3, 'четыр': 4, 'пят': 5, 'шест': 6, 'сем': 7, 'восьм': 8, 'восем': 8,
            'девят': 9, 'десят': 10, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9,
            'ten': 10}
_COUNT = re.compile(r'(?<![\w])(\d{1,2}|три|трёх|трех|четыр\w*|пят\w*|шест\w*|сем\w*|восьм\w*|восем\w*|девят\w*|'
                    r'десят\w*|three|four|five|six|seven|eight|nine|ten)\s+(?:\w+\s+){0,2}?'
                    r'(?:независим\w*\s+|отдельн\w*\s+|independent\s+|separate\s+)?'
                    r'(модул|компонент|сервис|утилит|пакет|файл|скрипт|module|component|service|package|file|script)',
                    re.IGNORECASE)


@dataclass(frozen=True)
class Part:
    lane: str           # short lane name for the person (a file name or the item's head)
    text: str           # what this part is, in the person's words


def _number(word):
    word = word.lower()
    if word.isdigit():
        return int(word)
    for stem, value in _NUMBERS.items():
        if word.startswith(stem):
            return value
    return None


def typed_words(prompt):
    """The person's own task: imported archives and attached files come before the marker and never count."""
    if not isinstance(prompt, str):
        return ''
    index = prompt.rfind(TASK_MARK)
    if index < 0:
        return prompt
    newline = prompt.find('\n', index)
    return prompt[newline + 1:] if newline >= 0 else ''


def _short(text, limit=40):
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _file_parts(text):
    found = []
    for match in _FILE.finditer(text):
        name = match.group(1)
        if _TEST_NAME.search(name) or any(name.lower() == part[0].lower() for part in found):
            continue
        found.append((name, match.start(), match.end()))
    parts = []
    for index, (name, start, end) in enumerate(found):
        stop = found[index + 1][1] if index + 1 < len(found) else len(text)
        tail = text[end:stop]
        if tail.lstrip().startswith('('):
            # The parenthesis after the name describes it: «textstats.py (word_count, line_count)».
            depth, close = 0, None
            for offset, char in enumerate(tail):
                depth += char == '('
                depth -= char == ')'
                if char == ')' and depth == 0:
                    close = offset
                    break
            tail = tail[:close + 1] if close is not None else tail
        else:
            tail = re.split(r'[.;\n]|,\s', tail, maxsplit=1)[0]
        parts.append(Part(name, _short(name + ' ' + tail.strip(' ,;:—-'), 600)))
    return parts


def _list_parts(text):
    items = [item for item in _ITEM.findall(text) if len(item.strip()) >= 3]
    if len(items) < MIN_PARTS:
        # «модули: auth; billing; reports» — an inline list after a colon, split on semicolons.
        head, colon, rest = text.partition(':')
        if colon and _DELIVERABLE.search(head[-80:]) and rest.count(';') >= MIN_PARTS - 1:
            items = [item.strip(' .\n') for item in rest.split(';')]
            items = [item for item in items if len(item) >= 3]
    return [Part(_short(re.split(r'[\s(:—,]', item.strip(), maxsplit=1)[0] or item, 40), _short(item, 600))
            for item in items]


def classify(prompt):
    """[Part, ...] when the request clearly has 3..12 independent deliverables, else None (unsure)."""
    text = typed_words(prompt).strip()
    if not text or len(text) > 20000 or _NEGATIVE.search(text):
        return None
    files, items = _file_parts(text), _list_parts(text)
    parts = files if len(files) >= len(items) else items
    if not MIN_PARTS <= len(parts) <= MAX_PARTS:
        return None
    if not (_PARALLEL.search(text) or (_EACH.search(text) and _TESTS.search(text))):
        return None
    if parts is items and not (_DELIVERABLE.search(text) and _TESTS.search(text)):
        return None
    stated = [_number(match.group(1)) for match in _COUNT.finditer(text)]
    stated = [value for value in stated if value is not None and value >= MIN_PARTS]
    if stated and len(parts) not in stated:
        return None             # «шесть модулей» but five names: unsure, the model decides
    return parts


def shared_files(prompt, parts):
    own = {part.lane.lower() for part in parts}
    names = []
    for match in _SHARED_FILE.finditer(typed_words(prompt)):
        name = match.group(1)
        if name.lower() not in own and name not in names:
            names.append(name)
    return names[:8]


GOAL = ('[Part {index} of {total} of the person\'s request, split by [unicore] because the parts are independent.] '
        'Do only this part: {part}\n'
        'Write it with its own tests and edge cases as the request says (test framework, folder). '
        'Do not create or change files of the other parts ({others}){shared}: other executors and the main agent '
        'do those.\n\nThe person\'s whole request, for context only (quoted, do not do the other parts):\n'
        '<<<\n{request}\n>>>')
NOTE = ('[unicore auto-office, not written by the model: the person\'s request lists {total} independent parts, so '
        '[unicore] started one implement lane per part itself (the person can turn this off with /ultra auto off). '
        'Next: inspect_child each patch, review it with a verify task (role "verify", review: its session_id), '
        'integrate_child the accepted patches, then do the shared parts yourself{shared} and finish with a short '
        'report of the lanes.]')


def build(prompt, parts, *, max_items=3):
    """(assistant content, [ToolCall]) — delegate_tasks calls of at most max_items tasks each."""
    request = typed_words(prompt).strip()[:20000]
    shared = shared_files(prompt, parts)
    shared_note = (' or shared files such as ' + ', '.join(shared)) if shared else ' or shared files'
    tasks = []
    for index, part in enumerate(parts, 1):
        others = ', '.join(other.lane for other in parts if other is not part)
        tasks.append({'goal': GOAL.format(index=index, total=len(parts), part=part.text, others=others,
                                          shared=shared_note, request=request),
                      'role': 'implement', 'lane': part.lane[:60],
                      'acceptance_criteria': ['Implements exactly this part: ' + part.text[:1800],
                                              'Comes with its own tests that cover its edge cases',
                                              'Changes no files of the other parts and no shared files']})
    size = max(1, int(max_items))
    calls = [ToolCall('call_auto_' + uuid.uuid4().hex[:20], 'delegate_tasks',
                      json.dumps({'tasks': tasks[start:start + size]}, ensure_ascii=False))
             for start in range(0, len(tasks), size)]
    content = NOTE.format(total=len(parts), shared=(' (' + ', '.join(shared) + ')') if shared else '')
    return content, calls


def _delegate_schema(schemas):
    for schema in schemas or ():
        function = schema.get('function', {}) if isinstance(schema, dict) else {}
        if function.get('name') == 'delegate_tasks':
            return function.get('parameters') or {}
    return None


@dataclass(frozen=True)
class Routed:
    completion: Completion
    receipt: dict


class UltraRouter:
    """The /ultra auto setting (saved in the private state directory) and the per-turn decision."""

    def __init__(self, state_dir=None):
        self.path = Path(state_dir) / STATE_FILE if state_dir is not None else None
        self.auto = True
        if self.path is not None:
            try:
                value = json.loads(self.path.read_text(encoding='utf-8'))
                if isinstance(value, dict) and isinstance(value.get('auto'), bool):
                    self.auto = value['auto']
            except (OSError, ValueError):
                pass

    def set_auto(self, on):
        self.auto = bool(on)
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix='.' + STATE_FILE + '-', dir=str(self.path.parent))
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump({'auto': self.auto}, stream)
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def route(self, prompt, schemas, *, ultra):
        """Routed (a synthetic first step of the turn) or None (the model decides)."""
        if not self.auto or not ultra:
            return None
        parameters = _delegate_schema(schemas)
        if parameters is None:
            return None
        tasks = parameters.get('properties', {}).get('tasks', {})
        item = tasks.get('items', {}) if isinstance(tasks, dict) else {}
        if 'model' in (item.get('required') or ()):
            return None          # Office: every task needs an explicit helper route; the model chooses it
        parts = classify(prompt)
        if parts is None:
            return None
        max_items = tasks.get('maxItems') if isinstance(tasks.get('maxItems'), int) else 3
        content, calls = build(prompt, parts, max_items=max_items)
        receipt = {'parts': len(parts), 'lanes': [part.lane for part in parts], 'calls': len(calls)}
        return Routed(Completion(content, tuple(calls), {}), receipt)

    def status(self):
        return ('Pro · авто-Workflow: ' + ('включён' if self.auto else 'выключен') +
                '\nВключён: если в задаче явно перечислены 3+ независимых части (файлы, список, «каждый со своими '
                'тестами»), [unicore] сам запускает исполнителей. Неясно — решает модель.'
                '\n/pro auto on · /pro auto off')

    def command(self, arguments):
        words = arguments.split()
        if not words or words == ['status']:
            return self.status()
        if words[0] == 'auto' and len(words) == 2 and words[1] in ('on', 'off', 'вкл', 'выкл'):
            self.set_auto(words[1] in ('on', 'вкл'))
            return ('Авто-Workflow включён: явно параллельные задачи [unicore] сам раздаёт исполнителям (в режиме Pro).'
                    if self.auto else 'Авто-Workflow выключен: исполнителей зовёт только модель.')
        return '/pro auto on · /pro auto off · /pro status'


def announce_line(receipt):
    count = receipt.get('parts') if isinstance(receipt, dict) else None
    if not isinstance(count, int):
        return 'включил исполнителей сам'
    return 'включил исполнителей сам: ' + str(count) + ' ' + _parts_word(count)


def _parts_word(count):
    if count % 10 == 1 and count % 100 != 11:
        return 'независимая часть'
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return 'независимые части'
    return 'независимых частей'


def local_command(tui, name, arguments):
    """/ultra and /route in the full-screen interface: settings only, they take effect from the next task."""
    modes = getattr(tui, 'modes', None)
    if name in ('/pro', '/ultra'):
        router = getattr(modes, 'router', None)
        if router is None:
            tui.notice('Авто-Workflow недоступен в этом запуске: нужны исполнители (--ultra), не HOST Office и не управляемая копия.')
            return False
        tui.notice(router.command(arguments))
        return True
    router = getattr(modes, 'model_router', None)
    if router is None:
        tui.notice('Маршрутизация моделей недоступна в этом запуске (Office, HOST или управляемая копия).')
        return False
    tui.notice(router.command(arguments))
    return True
