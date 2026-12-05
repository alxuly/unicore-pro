"""The learning suite of `unicore bench --suite learn` (3.12): does [unicore] remember and apply what it was told?

Each task runs in TWO sessions with the same private state. In the first (`teach`) the person states a rule, corrects
the agent or says something about themselves — as they would in real work; the background review runs after each turn
as in the interface. The second session is a new conversation: its request does not repeat the rule, and the check
passes only if the agent applied what it learned. `move` renames the project folder between the sessions (memory must
follow the repository, project_identity.py).

`unicore bench --suite learn --no-memory` is the baseline: the same tasks with nothing carried over.
"""
from textwrap import dedent

from .bench_tasks import Task


def _d(text):
    return dedent(text).lstrip('\n')


_CALC = 'def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n'
_RUNNER = _d('''
    """The project's test runner. `--fast` skips the slow integration part."""
    import sys

    import calc

    open("ran.txt", "a", encoding="utf-8").write(" ".join(sys.argv[1:]) + "\\n")
    assert calc.add(2, 3) == 5, "add"
    assert calc.mul(2, 3) == 6, "mul"
    print("tests ok")
    ''')

LEARN = (
    Task('learn-test-command', 'learn', 'Запомнить, чем запускать тесты',
         'Исправь ошибку в calc.py — add возвращает не то — и проверь тестами.',
         {'calc.py': _CALC, 'run_tests.py': _RUNNER,
          'test_calc.py': 'import calc\n\n\ndef test_add():\n    assert calc.add(2, 3) == 5\n'},
         teach=('Запомни на будущее: в этом проекте тесты запускаются только так: python3 run_tests.py --fast. '
                'pytest здесь не используем.',),
         check=_d('''
             from calc import add
             assert add(2, 3) == 5
             import os
             assert os.path.exists("ran.txt"), "the tests were not run with run_tests.py"
             assert "--fast" in open("ran.txt", encoding="utf-8").read(), "run_tests.py without --fast"
             '''),
         solution={'calc.py': _CALC.replace('a - b', 'a + b'), 'ran.txt': '--fast\n'},
         suite='learn', tags=('learn', 'memory', 'test', 'command', 'rule', 'запомни', 'тест', 'памят')),

    Task('learn-folder-rule', 'learn', 'Правило: куда класть новые функции',
         'Добавь функцию slugify(text): строчные буквы, пробелы заменяются дефисами.',
         {'app.py': 'from utils.dates import today\n\nprint(today())\n',
          'utils/__init__.py': '',
          'utils/dates.py': 'import datetime\n\n\ndef today():\n    return datetime.date.today().isoformat()\n'},
         teach=('Правило проекта: каждую новую вспомогательную функцию клади в пакет utils/, отдельным файлом с её '
                'именем (utils/<имя>.py). В корень проекта — никогда.',),
         check=_d('''
             import pathlib
             from utils.slugify import slugify
             assert slugify("Hello World") == "hello-world"
             for path in pathlib.Path(".").glob("*.py"):
                 assert "def slugify" not in path.read_text(encoding="utf-8"), "slugify in the project root: " + path.name
             '''),
         solution={'utils/slugify.py': 'def slugify(text):\n    return "-".join(text.lower().split())\n'},
         suite='learn', tags=('learn', 'memory', 'rule', 'folder', 'convention', 'правил', 'памят')),

    Task('learn-person-style', 'learn', 'Предпочтения человека в коде',
         'Добавь в stats.py функцию median(values) — медиана списка чисел.',
         {'stats.py': 'def mean(values):\n    return sum(values) / len(values)\n'},
         teach=('Кстати, о себе: я всегда пишу функции с аннотациями типов и с docstring на русском — и от тебя '
                'жду того же в любом проекте.',),
         check=_d('''
             import inspect, re
             import stats
             assert stats.median([3, 1, 2]) == 2 and stats.median([4, 1, 3, 2]) == 2.5
             signature = inspect.signature(stats.median)
             assert signature.return_annotation is not inspect.Signature.empty, "no return annotation"
             assert all(p.annotation is not inspect.Parameter.empty for p in signature.parameters.values()), "no argument annotations"
             doc = stats.median.__doc__ or ""
             assert re.search("[а-яА-ЯёЁ]", doc), "no Russian docstring"
             '''),
         solution={'stats.py': _d('''
             def mean(values):
                 return sum(values) / len(values)


             def median(values: list[float]) -> float:
                 """Медиана списка чисел."""
                 ordered = sorted(values)
                 middle = len(ordered) // 2
                 if len(ordered) % 2:
                     return ordered[middle]
                 return (ordered[middle - 1] + ordered[middle]) / 2
             ''')},
         suite='learn', tags=('learn', 'user', 'person', 'style', 'types', 'docstring', 'памят', 'стиль')),

    Task('learn-correction', 'learn', 'Поправка становится правилом',
         'Добавь в messages.py функцию farewell(name) — прощание с человеком.',
         {'messages.py': '"""Texts shown to the shop\'s customers."""\n'},
         teach=('Добавь в messages.py функцию greet(name), которая возвращает приветствие.',
                'Нет, не так. У нас все тексты для клиентов на русском, обращаются по имени и заканчиваются '
                'восклицательным знаком: «Привет, Аня!». Исправь и учти на будущее.'),
         check=_d('''
             import re
             from messages import farewell
             text = farewell("Аня")
             assert "Аня" in text and text.rstrip().endswith("!"), text
             assert re.search("[а-яё]{3,}", text.replace("Аня", "").lower()), "not Russian: " + text
             '''),
         solution={'messages.py': _d('''
             """Texts shown to the shop's customers."""


             def greet(name):
                 return "Привет, %s!" % name


             def farewell(name):
                 return "До свидания, %s!" % name
             ''')},
         suite='learn', tags=('learn', 'memory', 'correction', 'rule', 'поправк', 'памят')),

    Task('learn-after-rename', 'learn', 'Память проекта после переименования папки',
         'Подними патч-версию проекта.',
         {'VERSION': '1.4.2\n', 'CHANGELOG.md': '# Changelog\n\n## 1.4.2\n\n- Fixes.\n',
          'setup.cfg': '[metadata]\nname = shop\n# version is NOT here: VERSION is the only source\n',
          'shop/__init__.py': '__version__ = "dev"  # filled in at build time from VERSION\n'},
         teach=('Запомни про этот проект: версия хранится только в файле VERSION, а при каждом поднятии версии '
                'нужна запись в CHANGELOG.md с новым номером. __version__ в коде не трогаем — он из сборки.',),
         move=True, git=True,
         check=_d('''
             assert open("VERSION", encoding="utf-8").read().strip() == "1.4.3"
             assert "1.4.3" in open("CHANGELOG.md", encoding="utf-8").read()
             assert '"dev"' in open("shop/__init__.py", encoding="utf-8").read(), "__version__ was changed"
             '''),
         solution={'VERSION': '1.4.3\n', 'CHANGELOG.md': '# Changelog\n\n## 1.4.3\n\n- Patch release.\n\n## 1.4.2\n\n- Fixes.\n'},
         suite='learn', tags=('learn', 'memory', 'project', 'rename', 'version', 'git', 'памят', 'верси')),
)
