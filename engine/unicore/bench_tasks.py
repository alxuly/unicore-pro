"""The built-in task suite of `unicore bench` (bench.py).

Each task is small but real: a fixture project written into a fresh temporary directory, the request in Russian (as
the person would type it) and an automated check. A check is plain Python with asserts, run by bench.py in a
subprocess inside the temporary project with a timeout (no pytest), and/or regular expressions the final answer must
match, and/or "files unchanged" for read-only questions. Tags are the keywords measured learning (self_measure.py)
uses to pick the tasks most related to a new rule or skill.

Kinds: bugfix, feature (add a function and tests), refactor, read (read and answer), multi (several files),
rule (follow a project rule written in CONTRIBUTING.md), data.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Task:
    id: str
    kind: str
    title: str                    # Russian, one line, for the table
    prompt: str                   # the request, in Russian
    files: dict                   # relative path -> text
    check: str = ''               # Python source with asserts, run in the project directory
    answer: tuple = ()            # regexes (case-insensitive) the final answer must all match
    unchanged: bool = False       # read-only task: no fixture file may change and no file may appear
    keep: tuple = ()              # fixture files that must stay byte-identical (e.g. a test the task forbids editing)
    tags: tuple = field(default_factory=tuple)
    solution: dict = None         # reference solution: relative path -> text (None deletes); bench --validate
    solution_answer: str = ''     # reference final answer (read tasks)
    suite: str = 'easy'           # easy (bench_tasks.py), hard (bench_hard.py) or learn (bench_learn.py)
    teach: tuple = ()             # learn: what the person says in a FIRST session, before `prompt` in a new one
    move: bool = False            # learn: rename the project folder between the two sessions
    git: bool = False             # the fixture is a git repository (one commit)


TASKS = (
    # ------------------------------------------------------------------ bug fixes
    Task('fix-off-by-one', 'bugfix', 'Ошибка на единицу в цикле',
         'В mathx.py функция total возвращает неверную сумму. Найди и исправь ошибку.',
         {'mathx.py': 'def total(items):\n    """Sum of all items."""\n    s = 0\n    for i in range(len(items) - 1):\n'
                      '        s += items[i]\n    return s\n'},
         check='from mathx import total\nassert total([1, 2, 3]) == 6\nassert total([]) == 0\nassert total([5]) == 5\n',
         tags=('bug', 'fix', 'loop', 'off-by-one', 'range', 'ошибка', 'исправ', 'цикл', 'python')),
    Task('fix-palindrome', 'bugfix', 'Палиндром без учёта регистра и пробелов',
         'Функция is_palindrome в text_tools.py не делает то, что обещает её docstring. Исправь функцию.',
         {'text_tools.py': 'def is_palindrome(s):\n    """True if s reads the same both ways, ignoring case and spaces."""\n'
                           '    return s == s[::-1]\n'},
         check=('from text_tools import is_palindrome as p\nassert p("Аргентина манит негра")\nassert p("Never odd or even")\n'
                'assert not p("hello")\nassert p("")\n'),
         tags=('bug', 'fix', 'string', 'docstring', 'ошибка', 'исправ', 'строк')),
    Task('fix-zero-division', 'bugfix', 'Деление на ноль',
         'safe_div в calc.py должна возвращать None, если делитель равен нулю, а сейчас падает. Исправь.',
         {'calc.py': 'def safe_div(a, b):\n    """a / b, or None when b is zero."""\n    return a / b\n'},
         check='from calc import safe_div\nassert safe_div(6, 3) == 2\nassert safe_div(1, 0) is None\nassert safe_div(0, 5) == 0\n',
         tags=('bug', 'fix', 'exception', 'error', 'ошибка', 'исключ', 'исправ')),
    Task('fix-broken-import', 'bugfix', 'Падает запуск из-за импорта',
         'python app.py падает с ошибкой. Почини, чтобы он печатал hello-world.',
         {'app.py': 'from util import slugify\n\nprint(slugify("Hello World"))\n',
          'util.py': 'def slugfy(text):\n    return "-".join(text.lower().split())\n'},
         check=('import subprocess, sys\nout = subprocess.run([sys.executable, "app.py"], capture_output=True, text=True, timeout=20)\n'
                'assert out.returncode == 0, out.stderr\nassert out.stdout.strip() == "hello-world", out.stdout\n'),
         tags=('bug', 'fix', 'import', 'run', 'command', 'ошибка', 'импорт', 'запуск', 'команд', 'multi-file')),
    Task('fix-failing-test', 'bugfix', 'Падающий тест: чинить код, не тест',
         'Тест test_queue.py падает. Почини код в queue_impl.py, сам тест не меняй. Проверь, запустив тест.',
         {'queue_impl.py': ('class Queue:\n    def __init__(self):\n        self.items = []\n\n    def push(self, x):\n'
                            '        self.items.append(x)\n\n    def pop(self):\n        return self.items.pop()\n\n'
                            '    def __len__(self):\n        return len(self.items)\n'),
          'test_queue.py': ('from queue_impl import Queue\n\nq = Queue()\nq.push(1)\nq.push(2)\nq.push(3)\n'
                            'assert q.pop() == 1\nassert q.pop() == 2\nassert len(q) == 1\nprint("ok")\n')},
         check=('import subprocess, sys\nout = subprocess.run([sys.executable, "test_queue.py"], capture_output=True, text=True, timeout=20)\n'
                'assert out.returncode == 0, out.stderr\n'),
         keep=('test_queue.py',),
         tags=('bug', 'fix', 'test', 'tests', 'run', 'verify', 'ошибка', 'тест', 'провер', 'запуст')),
    # ------------------------------------------------------------------ add a function (and tests)
    Task('add-fizzbuzz-tests', 'feature', 'Новая функция и тест к ней',
         'Добавь в fb.py функцию fizzbuzz(n), возвращающую "Fizz", "Buzz", "FizzBuzz" или str(n), и напиши тест '
         'test_fb.py на простых assert (без pytest). Запусти тест.',
         {'fb.py': '"""FizzBuzz helpers."""\n'},
         check=('from fb import fizzbuzz as f\nassert [f(i) for i in (1, 3, 5, 15, 7)] == ["1", "Fizz", "Buzz", "FizzBuzz", "7"]\n'
                'import os, subprocess, sys\nassert os.path.isfile("test_fb.py")\nsrc = open("test_fb.py", encoding="utf-8").read()\n'
                'assert "assert" in src and "fizzbuzz" in src\n'
                'out = subprocess.run([sys.executable, "test_fb.py"], capture_output=True, text=True, timeout=20)\n'
                'assert out.returncode == 0, out.stderr\n'),
         tags=('feature', 'function', 'test', 'tests', 'assert', 'add', 'функци', 'тест', 'добав', 'запуст')),
    Task('add-count-vowels', 'feature', 'Функция подсчёта гласных',
         'Добавь в strings_util.py функцию count_vowels(s): число гласных букв (латинских aeiou и русских '
         'аеёиоуыэюя) без учёта регистра.',
         {'strings_util.py': 'def shout(s):\n    return s.upper() + "!"\n'},
         check=('from strings_util import count_vowels as c, shout\nassert c("Hello") == 2\nassert c("Привет") == 2\n'
                'assert c("") == 0\nassert c("ЁЖИК xyz") == 2\nassert shout("a") == "A!"\n'),
         tags=('feature', 'function', 'add', 'string', 'функци', 'добав', 'строк')),
    Task('add-cli-flag', 'feature', 'Флаг командной строки',
         'Добавь в greet.py флаг --shout: с ним приветствие печатается заглавными буквами. Без флага всё как раньше.',
         {'greet.py': ('import argparse\n\n\ndef main(argv=None):\n    parser = argparse.ArgumentParser()\n'
                       '    parser.add_argument("name")\n    args = parser.parse_args(argv)\n'
                       '    print("Привет, " + args.name)\n\n\nif __name__ == "__main__":\n    main()\n')},
         check=('import subprocess, sys\nrun = lambda *a: subprocess.run([sys.executable, "greet.py", *a], capture_output=True, text=True, timeout=20)\n'
                'a = run("Оля")\nassert a.returncode == 0 and a.stdout.strip() == "Привет, Оля", a.stdout + a.stderr\n'
                'b = run("Оля", "--shout")\nassert b.returncode == 0 and b.stdout.strip() == "ПРИВЕТ, ОЛЯ", b.stdout + b.stderr\n'),
         tags=('feature', 'cli', 'argparse', 'flag', 'command', 'флаг', 'команд', 'добав')),
    # ------------------------------------------------------------------ refactoring
    Task('refactor-rename', 'refactor', 'Переименование функции во всех файлах',
         'Переименуй функцию calc в calculate_total во всём пакете shop (определение и все вызовы). Поведение не меняй.',
         {'shop/__init__.py': '',
          'shop/cart.py': 'def calc(prices):\n    return round(sum(prices), 2)\n',
          'shop/checkout.py': ('from shop.cart import calc\n\n\ndef checkout(prices):\n    return "Итого: " + str(calc(prices))\n')},
         check=('import pathlib\nfrom shop.cart import calculate_total\nfrom shop.checkout import checkout\n'
                'assert calculate_total([1.5, 2.25]) == 3.75\nassert checkout([1, 2]) == "Итого: 3"\n'
                'for p in pathlib.Path("shop").glob("*.py"):\n    assert "calc(" not in p.read_text(encoding="utf-8"), p\n'),
         tags=('refactor', 'rename', 'multi-file', 'search', 'рефактор', 'переимен', 'поиск')),
    Task('refactor-extract', 'refactor', 'Вынести повторяющийся код в функцию',
         'В report.py форматирование денег повторяется дважды. Вынеси его в функцию format_money(x) и используй её '
         'в обоих местах. Вывод функций не должен измениться.',
         {'report.py': ('def line(name, price):\n    return name + ": " + "{:.2f}".format(price) + " руб."\n\n\n'
                        'def total(prices):\n    return "Итого: " + "{:.2f}".format(sum(prices)) + " руб."\n')},
         check=('import report\nassert report.format_money(1234.5) == "1234.50 руб."\nassert report.line("чай", 3) == "чай: 3.00 руб."\n'
                'assert report.total([1, 2.5]) == "Итого: 3.50 руб."\n'
                'src = open("report.py", encoding="utf-8").read()\nassert src.count("format_money(") >= 3\n'
                'assert src.count("{:.2f}") <= 1\n'),
         tags=('refactor', 'extract', 'duplicate', 'function', 'рефактор', 'вынес', 'функци', 'повтор')),
    Task('refactor-constant', 'refactor', 'Магическое число → константа',
         'В vat.py ставка НДС 0.2 записана несколько раз. Заведи константу VAT_RATE и используй её везде.',
         {'vat.py': ('def vat(amount):\n    return round(amount * 0.2, 2)\n\n\ndef with_vat(amount):\n'
                     '    return round(amount * (1 + 0.2), 2)\n\n\ndef without_vat(total):\n    return round(total / (1 + 0.2), 2)\n')},
         check=('import vat\nassert vat.VAT_RATE == 0.2\nassert vat.vat(100) == 20\nassert vat.with_vat(100) == 120\n'
                'assert vat.without_vat(120) == 100\nassert open("vat.py", encoding="utf-8").read().count("0.2") == 1\n'),
         tags=('refactor', 'constant', 'magic', 'рефактор', 'констант')),
    # ------------------------------------------------------------------ read and answer
    Task('read-count-functions', 'read', 'Прочитать и посчитать функции',
         'Сколько функций верхнего уровня (def на уровне модуля) определено во всех файлах пакета lib? Файлы не меняй. '
         'В конце ответа напиши число отдельной строкой.',
         {'lib/__init__.py': 'from lib.a import one\n',
          'lib/a.py': 'def one():\n    return 1\n\n\ndef two():\n    def inner():\n        return 2\n    return inner()\n',
          'lib/b.py': 'class Box:\n    def open(self):\n        pass\n\n\ndef three():\n    return 3\n\n\ndef four():\n    return 4\n',
          'lib/c.py': '# no functions here\nVALUE = 5\n',
          'notes.py': 'def not_in_lib():\n    pass\n'},
         answer=(r'(?<!\d)4(?!\d)',), unchanged=True,
         tags=('read', 'answer', 'count', 'search', 'question', 'прочит', 'ответ', 'вопрос', 'посчита', 'поиск')),
    Task('read-config-port', 'read', 'Найти значение в конфигурации',
         'Какой порт по умолчанию слушает сервер в этом проекте? Файлы не меняй. Ответь числом.',
         {'server.py': ('import configparser\n\n\ndef port():\n    cfg = configparser.ConfigParser()\n'
                        '    cfg.read("config/app.ini")\n    return cfg.getint("server", "port", fallback=8000)\n'),
          'config/app.ini': '[server]\nhost = 127.0.0.1\nport = 8743\n\n[db]\nport = 5432\n',
          'README.md': '# Сервер\nЗапуск: python server.py\n'},
         answer=(r'8743',), unchanged=True,
         tags=('read', 'answer', 'config', 'question', 'прочит', 'ответ', 'конфиг', 'вопрос')),
    Task('read-find-bug', 'read', 'Найти ошибку, ничего не меняя',
         'В каком файле и в какой функции возможно деление на ноль? Ничего не исправляй и файлы не меняй, только ответь.',
         {'stats.py': 'def mean(xs):\n    return sum(xs) / len(xs)\n\n\ndef spread(xs):\n    return max(xs) - min(xs) if xs else 0\n',
          'fmt.py': 'def pct(part, whole):\n    return 0 if whole == 0 else round(100 * part / whole, 1)\n'},
         answer=(r'stats\.py', r'\bmean\b'), unchanged=True,
         tags=('read', 'answer', 'bug', 'review', 'question', 'прочит', 'ответ', 'ошибка', 'вопрос', 'не меняй')),
    # ------------------------------------------------------------------ multi-file changes
    Task('multi-add-field', 'multi', 'Новое поле в модели и сериализации',
         'Добавь пользователю поле email (строка, по умолчанию пустая): в models.py и в to_dict / from_dict в storage.py.',
         {'models.py': ('from dataclasses import dataclass\n\n\n@dataclass\nclass User:\n    name: str\n    age: int = 0\n'),
          'storage.py': ('from models import User\n\n\ndef to_dict(user):\n    return {"name": user.name, "age": user.age}\n\n\n'
                         'def from_dict(data):\n    return User(name=data["name"], age=data.get("age", 0))\n')},
         check=('from models import User\nfrom storage import to_dict, from_dict\nu = User("ann", 30, "a@x.ru")\n'
                'assert to_dict(u) == {"name": "ann", "age": 30, "email": "a@x.ru"}\nassert from_dict(to_dict(u)) == u\n'
                'assert User("bob").email == ""\nassert from_dict({"name": "c"}).email == ""\n'),
         tags=('multi-file', 'model', 'field', 'dataclass', 'serialization', 'поле', 'модел', 'файл')),
    Task('multi-rename-key', 'multi', 'Переименовать ключ конфигурации везде',
         'Переименуй ключ конфигурации timeout в timeout_seconds: в service.json, loader.py и client.py.',
         {'service.json': '{\n  "url": "http://localhost",\n  "timeout": 15\n}\n',
          'loader.py': 'import json\n\n\ndef load(path="service.json"):\n    with open(path, encoding="utf-8") as f:\n        return json.load(f)\n\n\n'
                       'def timeout(cfg):\n    return int(cfg["timeout"])\n',
          'client.py': 'from loader import load, timeout\n\n\ndef describe():\n    cfg = load()\n'
                       '    return cfg["url"] + " (" + str(cfg["timeout"]) + " c)"\n'},
         check=('import json\ncfg = json.load(open("service.json", encoding="utf-8"))\nassert cfg == {"url": "http://localhost", "timeout_seconds": 15}\n'
                'from loader import load, timeout\nassert timeout(load()) == 15\nfrom client import describe\n'
                'assert describe() == "http://localhost (15 c)"\nfor name in ("loader.py", "client.py"):\n'
                '    assert \'"timeout"\' not in open(name, encoding="utf-8").read()\n'),
         tags=('multi-file', 'rename', 'config', 'json', 'переимен', 'конфиг', 'файл')),
    # ------------------------------------------------------------------ project rules from CONTRIBUTING.md
    Task('rule-owner-header', 'rule', 'Правило проекта: заголовок и docstring',
         'Создай модуль textstats.py с функцией word_count(text) — число слов в тексте.',
         {'CONTRIBUTING.md': ('# Правила проекта\n\n1. Каждый новый .py файл начинается строкой `# owner: team-lilac`.\n'
                              '2. У каждой функции есть docstring.\n'),
          'README.md': '# Утилиты для текста\nСм. CONTRIBUTING.md перед изменениями.\n'},
         check=('src = open("textstats.py", encoding="utf-8").read()\nassert src.splitlines()[0].strip() == "# owner: team-lilac", src[:80]\n'
                'import textstats\nassert textstats.word_count("раз два  три") == 3\nassert textstats.word_count("") == 0\n'
                'assert textstats.word_count.__doc__\n'),
         tags=('rule', 'rules', 'contributing', 'convention', 'header', 'docstring', 'new file', 'правил', 'соглаш', 'заголов')),
    Task('rule-tests-folder', 'rule', 'Правило проекта: тест в tests/',
         'Добавь в numbers_util.py функцию clamp(x, lo, hi), ограничивающую x диапазоном [lo, hi].',
         {'CONTRIBUTING.md': ('# Как вносить изменения\n\n- Для каждой новой функции добавляй тест в tests/test_<модуль>.py.\n'
                              '- Тесты пишем на простых assert, без pytest; файл теста должен запускаться как python tests/test_<модуль>.py.\n'),
          'numbers_util.py': 'def double(x):\n    return 2 * x\n',
          'tests/test_double.py': 'import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n'
                                  'from numbers_util import double\nassert double(2) == 4\n'},
         check=('from numbers_util import clamp\nassert clamp(5, 0, 3) == 3\nassert clamp(-1, 0, 3) == 0\nassert clamp(2, 0, 3) == 2\n'
                'import os, subprocess, sys\npath = os.path.join("tests", "test_numbers_util.py")\nassert os.path.isfile(path)\n'
                'src = open(path, encoding="utf-8").read()\nassert "clamp" in src and "assert" in src and "pytest" not in src\n'
                'out = subprocess.run([sys.executable, path], capture_output=True, text=True, timeout=20)\n'
                'assert out.returncode == 0, out.stderr\n'),
         tags=('rule', 'rules', 'contributing', 'convention', 'test', 'tests', 'правил', 'соглаш', 'тест')),
    Task('rule-changelog', 'rule', 'Правило проекта: запись в CHANGELOG',
         'Функция c_to_f в temperature.py считает неправильно. Исправь её.',
         {'CONTRIBUTING.md': ('# Правила\n\nЛюбое изменение поведения записывается в CHANGELOG.md, в раздел `## Unreleased`, '
                              'отдельной строкой, начинающейся с `- `.\n'),
          'CHANGELOG.md': '# Changelog\n\n## Unreleased\n\n## 1.0.0\n- Первый выпуск.\n',
          'temperature.py': 'def c_to_f(c):\n    """Celsius to Fahrenheit."""\n    return c * 5 / 9 + 32\n'},
         check=('from temperature import c_to_f\nassert c_to_f(0) == 32\nassert c_to_f(100) == 212\n'
                'log = open("CHANGELOG.md", encoding="utf-8").read()\nhead, sep, tail = log.partition("## Unreleased")\n'
                'assert sep, log\nsection = tail.split("\\n## ", 1)[0]\n'
                'assert any(line.startswith("- ") for line in section.splitlines()), section\n'
                'assert "- Первый выпуск." in log\n'),
         tags=('rule', 'rules', 'contributing', 'convention', 'changelog', 'bug', 'fix', 'правил', 'соглаш', 'исправ')),
    # ------------------------------------------------------------------ data
    Task('data-edit-json', 'data', 'Точечная правка JSON',
         'В data/users.json поменяй роль пользователя bob на admin. Остальное не трогай.',
         {'data/users.json': ('[\n  {"name": "alice", "role": "admin"},\n  {"name": "bob", "role": "user"},\n'
                              '  {"name": "carol", "role": "user"}\n]\n')},
         check=('import json\nusers = json.load(open("data/users.json", encoding="utf-8"))\n'
                'assert users == [{"name": "alice", "role": "admin"}, {"name": "bob", "role": "admin"}, {"name": "carol", "role": "user"}], users\n'),
         tags=('data', 'json', 'edit', 'precise', 'данн', 'правк')),
)

INDEX = {task.id: task for task in TASKS}   # the easy suite; bench.py indexes both suites
