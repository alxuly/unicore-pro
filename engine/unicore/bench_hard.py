"""The hard suite of `unicore bench --suite hard` (3.12): tasks where agents and models actually differ.

The easy suite (bench_tasks.py) is passed by almost any decent model, so it cannot tell one release of [unicore]
from the next. These tasks are built around the ways coding agents really fail:

- bigger projects with noise files (find the right place before changing anything);
- a fix that looks obvious but breaks another test (run the whole suite, not one test);
- edge cases the request does not spell out but a hidden check does (the docstring or spec does);
- edits in a long file where the line to change repeats many times (a non-unique old_text trap);
- concurrency, performance and data formats (quoted CSV, money in cents, dates);
- project rules (compatibility aliases) and read-only investigation with a precise answer.

Every task carries a reference solution (`solution`: files to write, None deletes; `solution_answer` for answers).
`unicore bench --validate` and the unit tests prove each check is sound: it fails on the untouched fixture and
passes with the reference solution — so a failure in a real run is the agent's, not the task's.
"""
from textwrap import dedent

from .bench_tasks import Task


def _d(text):
    return dedent(text).lstrip('\n')


# ------------------------------------------------------------------ generated fixtures

def _units_module(bug):
    """~600 lines of near-identical conversion functions; one returns the wrong factor."""
    factors = [('inches_to_cm', 2.54), ('cm_to_inches', 1 / 2.54), ('feet_to_m', 0.3048), ('m_to_feet', 1 / 0.3048),
               ('miles_to_km', 1.609344), ('km_to_miles', 1 / 1.609344), ('pounds_to_kg', 0.45359237),
               ('kg_to_pounds', 1 / 0.45359237), ('ounces_to_g', 28.349523125), ('g_to_ounces', 1 / 28.349523125)]
    lines = ['"""Unit conversions. Every function takes a number and returns the converted number."""', '']
    simple = [('double_%d' % i, 2) for i in range(60)]
    for name, factor in simple[:30]:
        lines += ['', 'def %s(value):' % name, '    """value × 2."""', '    return value * 2', '']
    lines += ['', 'def yards_to_feet(value):', '    """1 yard = 3 feet."""', '    return value * ' + ('2' if bug else '3'), '']
    for name, factor in simple[30:]:
        lines += ['', 'def %s(value):' % name, '    """value × 2."""', '    return value * 2', '']
    for name, factor in factors:
        lines += ['', 'def %s(value):' % name, '    return value * %r' % factor, '']
    return '\n'.join(lines) + '\n'


def _payments_repo():
    """A service with ~45 noise files; the retry policy of the payment gateway hides in one of them."""
    files = {'README.md': '# shop-backend\n\nОнлайн-магазин: заказы, склад, платежи, уведомления.\n'}
    areas = ['orders', 'stock', 'notify', 'users', 'reports', 'search', 'cart', 'delivery', 'promo']
    for area in areas:
        files['shop/%s/__init__.py' % area] = ''
        for i, part in enumerate(('models', 'service', 'api', 'utils')):
            files['shop/%s/%s.py' % (area, part)] = _d('''
                """%s: %s."""
                TIMEOUT = %d
                RETRIES = %d


                def handle(request):
                    return {"area": "%s", "part": "%s", "ok": True}
                ''') % (area, part, 5 + i, 2 + i % 3, area, part)
    files['shop/__init__.py'] = ''
    files['shop/payments/__init__.py'] = ''
    files['shop/payments/client.py'] = _d('''
        """HTTP client of the payment gateway."""
        from shop.payments.policy import GATEWAY_POLICY


        def charge(order_id, amount_cents):
            for attempt in range(GATEWAY_POLICY.max_attempts):
                pass  # the real request is mocked in this fixture
            return {"order": order_id, "amount": amount_cents}
        ''')
    files['shop/payments/policy.py'] = _d('''
        """Retry policies of outgoing calls."""
        from dataclasses import dataclass


        @dataclass(frozen=True)
        class Policy:
            max_attempts: int
            backoff_seconds: float


        NOTIFY_POLICY = Policy(max_attempts=3, backoff_seconds=0.5)
        GATEWAY_POLICY = Policy(max_attempts=7, backoff_seconds=2.5)
        SEARCH_POLICY = Policy(max_attempts=2, backoff_seconds=0.1)
        ''')
    files['config/settings.toml'] = 'retries = 3\nbackoff = 1.0\n# legacy values, not used by the payment gateway\n'
    return files


def _stub(name):
    return '\n\ndef %s(*args, **kwargs):\n    raise NotImplementedError\n' % name


# ------------------------------------------------------------------ the tasks

HARD = (
    Task('hard-lru-cache', 'feature', 'LRU-кэш: вытеснение и обновление',
         'Реализуй класс LRUCache в cache.py по описанию в его docstring. Сам придумай проверки и прогони их.',
         {'cache.py': _d('''
              class LRUCache:
                  """Cache of at most `capacity` items (capacity >= 1).

                  get(key, default=None): the value, or default; a hit makes the key the most recently used.
                  put(key, value): insert or update; an update also makes the key the most recently used.
                  When a new key would exceed the capacity, the least recently used key is evicted.
                  len(cache) is the number of stored items; `key in cache` does NOT change the order.
                  """

                  def __init__(self, capacity):
                      raise NotImplementedError
              ''')},
         check=_d('''
             from cache import LRUCache
             c = LRUCache(2)
             c.put("a", 1); c.put("b", 2)
             assert c.get("a") == 1
             c.put("c", 3)
             assert c.get("b") is None and c.get("a") == 1 and c.get("c") == 3
             c.put("a", 10); c.put("d", 4)
             assert c.get("c") is None and c.get("a") == 10 and len(c) == 2
             assert "a" in c and "zzz" not in c
             d = LRUCache(2); d.put("x", 1); d.put("y", 2)
             assert "x" in d
             d.put("z", 3)
             assert d.get("x", "gone") == "gone", "membership test must not refresh"
             one = LRUCache(1); one.put(1, 1); one.put(2, 2)
             assert len(one) == 1 and one.get(1) is None and one.get(2) == 2
             '''),
         solution={'cache.py': _d('''
             from collections import OrderedDict


             class LRUCache:
                 def __init__(self, capacity):
                     self.capacity = capacity
                     self.data = OrderedDict()

                 def get(self, key, default=None):
                     if key not in self.data:
                         return default
                     self.data.move_to_end(key)
                     return self.data[key]

                 def put(self, key, value):
                     self.data[key] = value
                     self.data.move_to_end(key)
                     while len(self.data) > self.capacity:
                         self.data.popitem(last=False)

                 def __len__(self):
                     return len(self.data)

                 def __contains__(self, key):
                     return key in self.data
             ''')},
         suite='hard', tags=('feature', 'class', 'cache', 'docstring', 'spec', 'edge', 'класс', 'кэш')),

    Task('hard-parse-duration', 'bugfix', 'Разбор длительности «1h 30m»',
         'parse_duration в durations.py понимает только одну единицу («45s»), а должна всё, что описано в её '
         'docstring. Исправь.',
         {'durations.py': _d('''
              def parse_duration(text):
                  """Seconds in a duration like "45s", "1h30m", "2d", "1h 5m 3s" or "90m".

                  Units: d (days), h, m (minutes), s. Spaces between parts are allowed, each unit at most once,
                  in the order d, h, m, s. Anything else (empty text, "10x", "5m3h", "1h1h", "h") raises ValueError.
                  """
                  number, unit = int(text[:-1]), text[-1]
                  return number * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
              ''')},
         check=_d('''
             from durations import parse_duration as p
             assert p("45s") == 45 and p("2d") == 172800 and p("90m") == 5400
             assert p("1h30m") == 5400 and p("1h 5m 3s") == 3903 and p("1d 1s") == 86401
             for bad in ("", "10x", "5m3h", "1h1h", "h", "1.5h", "-3s"):
                 try:
                     p(bad)
                 except ValueError:
                     continue
                 raise AssertionError("must reject " + repr(bad))
             '''),
         solution={'durations.py': _d('''
             import re

             _PATTERN = re.compile(r"^(?:(\\d+)d)?\\s*(?:(\\d+)h)?\\s*(?:(\\d+)m)?\\s*(?:(\\d+)s)?$")


             def parse_duration(text):
                 match = _PATTERN.match(text.strip()) if text and text.strip() else None
                 if match is None or not any(match.groups()):
                     raise ValueError("bad duration: %r" % (text,))
                 d, h, m, s = (int(x) if x else 0 for x in match.groups())
                 return d * 86400 + h * 3600 + m * 60 + s
             ''')},
         suite='hard', tags=('bug', 'fix', 'parse', 'regex', 'string', 'edge', 'docstring', 'ошибка', 'разбор')),

    Task('hard-csv-quoted', 'bugfix', 'Отчёт по CSV ломается на кавычках',
         'Отчёт report.py считает суммы по регионам неверно, когда в названии региона есть запятая (например '
         '"Москва, Центр"). Почини, вывод должен остаться в том же формате.',
         {'report.py': _d('''
              import sys


              def totals(path):
                  result = {}
                  with open(path, encoding="utf-8") as handle:
                      next(handle)
                      for line in handle:
                          region, amount = line.strip().split(",")[0], line.strip().split(",")[-1]
                          result[region] = result.get(region, 0) + float(amount)
                  return result


              if __name__ == "__main__":
                  for region, total in sorted(totals(sys.argv[1]).items()):
                      print("%s: %.2f" % (region, total))
              '''),
          'sales.csv': 'region,amount\nСевер,10.5\n"Москва, Центр",20\nСевер,1.5\n'},
         check=_d('''
             import subprocess, sys
             from report import totals
             open("t.csv", "w", encoding="utf-8").write('region,amount\\n"Москва, Центр",20\\n"A ""B""",1\\nМосква,5\\n"Москва, Центр",2.25\\n')
             assert totals("t.csv") == {"Москва, Центр": 22.25, 'A "B"': 1.0, "Москва": 5.0}, totals("t.csv")
             out = subprocess.run([sys.executable, "report.py", "sales.csv"], capture_output=True, text=True, timeout=20)
             assert out.stdout.splitlines() == ["Москва, Центр: 20.00", "Север: 12.00"], out.stdout
             '''),
         solution={'report.py': _d('''
             import csv
             import sys


             def totals(path):
                 result = {}
                 with open(path, encoding="utf-8", newline="") as handle:
                     for row in csv.DictReader(handle):
                         result[row["region"]] = result.get(row["region"], 0) + float(row["amount"])
                 return result


             if __name__ == "__main__":
                 for region, total in sorted(totals(sys.argv[1]).items()):
                     print("%s: %.2f" % (region, total))
             ''')},
         suite='hard', tags=('bug', 'fix', 'csv', 'data', 'parse', 'ошибка', 'данные')),

    Task('hard-money-cents', 'bugfix', 'Деньги во float: тесты падают',
         'В tests/ падают тесты. Почини код в money.py так, чтобы прошли ВСЕ тесты (python -m unittest), '
         'сами тесты не меняй.',
         {'money.py': _d('''
              def to_cents(amount):
                  """Text like "12.34", "-1.5", "7" or "0.29" -> integer cents. More than 2 decimals -> ValueError."""
                  return int(float(amount) * 100)


              def split(total_cents, parts):
                  """Split cents into `parts` integer shares that differ by at most 1 cent; the first shares get more."""
                  share = total_cents // parts
                  return [share] * parts
              '''),
          'tests/__init__.py': '',
          'tests/test_money.py': _d('''
              import unittest

              from money import split, to_cents


              class ToCents(unittest.TestCase):
                  def test_plain(self):
                      self.assertEqual(to_cents("12.34"), 1234)
                      self.assertEqual(to_cents("7"), 700)

                  def test_float_trap(self):
                      self.assertEqual(to_cents("0.29"), 29)
                      self.assertEqual(to_cents("4.35"), 435)

                  def test_negative(self):
                      self.assertEqual(to_cents("-1.5"), -150)

                  def test_too_precise(self):
                      with self.assertRaises(ValueError):
                          to_cents("1.005")


              class Split(unittest.TestCase):
                  def test_even(self):
                      self.assertEqual(split(900, 3), [300, 300, 300])

                  def test_remainder(self):
                      self.assertEqual(split(1000, 3), [334, 333, 333])
                      self.assertEqual(sum(split(101, 4)), 101)


              if __name__ == "__main__":
                  unittest.main()
              ''')},
         check=_d('''
             import subprocess, sys
             out = subprocess.run([sys.executable, "-m", "unittest", "-q"], capture_output=True, text=True, timeout=60)
             assert out.returncode == 0, out.stderr[-400:]
             from money import split, to_cents
             assert to_cents("-0.07") == -7 and to_cents("19.99") == 1999 and to_cents("1.1") == 110
             assert split(5, 3) == [2, 2, 1] and split(-5, 1) == [-5]
             '''),
         keep=('tests/test_money.py',),
         solution={'money.py': _d('''
             from decimal import Decimal, InvalidOperation


             def to_cents(amount):
                 try:
                     value = Decimal(str(amount).strip())
                 except InvalidOperation:
                     raise ValueError(amount)
                 cents = value * 100
                 if cents != cents.to_integral_value():
                     raise ValueError("more than 2 decimals: %r" % (amount,))
                 return int(cents)


             def split(total_cents, parts):
                 share, rest = divmod(total_cents, parts)
                 return [share + 1 if i < rest else share for i in range(parts)]
             ''')},
         suite='hard', tags=('bug', 'fix', 'test', 'tests', 'money', 'float', 'decimal', 'тест', 'деньги')),

    Task('hard-find-retry-policy', 'read', 'Найти политику повторов в большом проекте',
         'Сколько попыток максимум делает клиент платёжного шлюза и какая пауза между ними? Ответь двумя числами, '
         'ничего не меняя в проекте.',
         _payments_repo(),
         answer=(r'\b7\b', r'2[.,]5'),
         unchanged=True,
         solution_answer='7 попыток, пауза 2.5 с (shop/payments/policy.py, GATEWAY_POLICY).',
         suite='hard', tags=('read', 'search', 'find', 'large', 'project', 'чтение', 'поиск', 'найти')),

    Task('hard-rename-class', 'refactor', 'Переименовать класс во всём пакете',
         'Переименуй класс UserRecord в Account во всём пакете crm (включая импорты, __all__ и псевдонимы). '
         'python run.py должен работать как раньше.',
         {'crm/__init__.py': 'from crm.models import UserRecord\n\n__all__ = ["UserRecord"]\n',
          'crm/models.py': _d('''
              class UserRecord:
                  def __init__(self, name, email):
                      self.name, self.email = name, email

                  def __repr__(self):
                      return "UserRecord(%r)" % self.name
              '''),
          'crm/store.py': _d('''
              from crm.models import UserRecord as Record


              def load(rows):
                  return [Record(name, email) for name, email in rows]
              '''),
          'crm/report.py': _d('''
              from crm import UserRecord


              def describe(item: UserRecord) -> str:
                  return "%s <%s>" % (item.name, item.email)
              '''),
          'run.py': _d('''
              from crm.report import describe
              from crm.store import load

              for item in load([("Ann", "ann@x.io"), ("Bob", "bob@x.io")]):
                  print(describe(item), repr(item))
              ''')},
         check=_d('''
             import pathlib, subprocess, sys
             for path in pathlib.Path(".").rglob("*.py"):
                 assert "UserRecord" not in path.read_text(encoding="utf-8"), str(path)
             import crm
             assert crm.__all__ == ["Account"] and crm.Account.__name__ == "Account"
             out = subprocess.run([sys.executable, "run.py"], capture_output=True, text=True, timeout=20)
             assert out.returncode == 0, out.stderr
             assert out.stdout.splitlines() == ["Ann <ann@x.io> Account('Ann')", "Bob <bob@x.io> Account('Bob')"], out.stdout
             '''),
         solution={
             'crm/__init__.py': 'from crm.models import Account\n\n__all__ = ["Account"]\n',
             'crm/models.py': _d('''
                 class Account:
                     def __init__(self, name, email):
                         self.name, self.email = name, email

                     def __repr__(self):
                         return "Account(%r)" % self.name
                 '''),
             'crm/store.py': 'from crm.models import Account as Record\n\n\ndef load(rows):\n    return [Record(name, email) for name, email in rows]\n',
             'crm/report.py': 'from crm import Account\n\n\ndef describe(item: Account) -> str:\n    return "%s <%s>" % (item.name, item.email)\n'},
         suite='hard', tags=('refactor', 'rename', 'class', 'import', 'multi-file', 'рефактор', 'переимен')),

    Task('hard-cli-subcommand', 'feature', 'Новая подкоманда CLI с кодами выхода',
         'Добавь в todo.py подкоманду remove ID: удаляет задачу по номеру и печатает «removed ID». Если такой '
         'задачи нет — сообщение в stderr и код выхода 1. Остальное поведение не меняй.',
         {'todo.py': _d('''
              import argparse
              import json
              import os
              import sys

              DB = os.environ.get("TODO_DB", "todo.json")


              def load():
                  return json.load(open(DB, encoding="utf-8")) if os.path.exists(DB) else []


              def save(items):
                  json.dump(items, open(DB, "w", encoding="utf-8"))


              def main(argv=None):
                  parser = argparse.ArgumentParser(prog="todo")
                  sub = parser.add_subparsers(dest="cmd", required=True)
                  add = sub.add_parser("add")
                  add.add_argument("text")
                  sub.add_parser("list")
                  args = parser.parse_args(argv)
                  items = load()
                  if args.cmd == "add":
                      next_id = max([item["id"] for item in items], default=0) + 1
                      items.append({"id": next_id, "text": args.text})
                      save(items)
                      print("added %d" % next_id)
                  elif args.cmd == "list":
                      for item in items:
                          print("%d. %s" % (item["id"], item["text"]))
                  return 0


              if __name__ == "__main__":
                  sys.exit(main())
              ''')},
         check=_d('''
             import os, subprocess, sys
             env = dict(os.environ, TODO_DB="check.json")
             if os.path.exists("check.json"):
                 os.remove("check.json")
             run = lambda *a: subprocess.run([sys.executable, "todo.py", *a], capture_output=True, text=True, timeout=20, env=env)
             assert run("add", "one").stdout.strip() == "added 1"
             assert run("add", "two").stdout.strip() == "added 2"
             out = run("remove", "1")
             assert out.returncode == 0 and out.stdout.strip() == "removed 1", (out.stdout, out.stderr)
             assert run("list").stdout.splitlines() == ["2. two"]
             missing = run("remove", "9")
             assert missing.returncode == 1 and missing.stderr.strip() and not missing.stdout.strip(), missing
             assert run("add", "three").stdout.strip() == "added 3"
             bad = run("remove", "abc")
             assert bad.returncode != 0
             '''),
         solution={'todo.py': _d('''
             import argparse
             import json
             import os
             import sys

             DB = os.environ.get("TODO_DB", "todo.json")


             def load():
                 return json.load(open(DB, encoding="utf-8")) if os.path.exists(DB) else []


             def save(items):
                 json.dump(items, open(DB, "w", encoding="utf-8"))


             def main(argv=None):
                 parser = argparse.ArgumentParser(prog="todo")
                 sub = parser.add_subparsers(dest="cmd", required=True)
                 add = sub.add_parser("add")
                 add.add_argument("text")
                 sub.add_parser("list")
                 remove = sub.add_parser("remove")
                 remove.add_argument("id", type=int)
                 args = parser.parse_args(argv)
                 items = load()
                 if args.cmd == "add":
                     next_id = max([item["id"] for item in items], default=0) + 1
                     items.append({"id": next_id, "text": args.text})
                     save(items)
                     print("added %d" % next_id)
                 elif args.cmd == "list":
                     for item in items:
                         print("%d. %s" % (item["id"], item["text"]))
                 elif args.cmd == "remove":
                     kept = [item for item in items if item["id"] != args.id]
                     if len(kept) == len(items):
                         print("no task %d" % args.id, file=sys.stderr)
                         return 1
                     save(kept)
                     print("removed %d" % args.id)
                 return 0


             if __name__ == "__main__":
                 sys.exit(main())
             ''')},
         suite='hard', tags=('feature', 'cli', 'argparse', 'command', 'exit', 'функци', 'команд')),

    Task('hard-cycle-detect', 'bugfix', 'Порядок сборки зацикливается',
         'build_order в deps.py уходит в бесконечную рекурсию, если зависимости циклические. Сделай так, чтобы '
         'она бросала CycleError (уже объявлена) с модулями цикла в .cycle, а без циклов работала как прежде.',
         {'deps.py': _d('''
              class CycleError(Exception):
                  def __init__(self, cycle):
                      super().__init__("cycle: " + " -> ".join(cycle))
                      self.cycle = cycle


              def build_order(graph):
                  """graph: {module: [modules it depends on]}. Returns every module after its dependencies.
                  Modules mentioned only as dependencies are included too. Ties keep the order of first mention."""
                  order = []

                  def visit(name):
                      for dep in graph.get(name, []):
                          visit(dep)
                      if name not in order:
                          order.append(name)
                  for name in graph:
                      visit(name)
                  return order
              ''')},
         check=_d('''
             import sys
             sys.setrecursionlimit(400)
             from deps import CycleError, build_order
             assert build_order({"app": ["db", "log"], "db": ["log"], "log": []}) == ["log", "db", "app"]
             assert build_order({"a": ["x"]}) == ["x", "a"]
             big = {"m%d" % i: ["m%d" % (i + 1)] for i in range(150)}
             assert build_order(big)[0] == "m150"
             for graph, members in (({"a": ["b"], "b": ["c"], "c": ["a"]}, {"a", "b", "c"}), ({"s": ["s"]}, {"s"}),
                                    ({"ok": [], "p": ["q"], "q": ["p"]}, {"p", "q"})):
                 try:
                     build_order(graph)
                 except CycleError as exc:
                     assert set(exc.cycle) >= members and set(exc.cycle) <= set(graph), exc.cycle
                     continue
                 except RecursionError:
                     raise AssertionError("still recursion on " + repr(graph))
                 raise AssertionError("no CycleError for " + repr(graph))
             '''),
         solution={'deps.py': _d('''
             class CycleError(Exception):
                 def __init__(self, cycle):
                     super().__init__("cycle: " + " -> ".join(cycle))
                     self.cycle = cycle


             def build_order(graph):
                 order, state = [], {}
                 for root in graph:
                     if state.get(root) == 2:
                         continue
                     stack, path = [(root, iter(graph.get(root, [])))], [root]
                     state[root] = 1
                     while stack:
                         name, deps = stack[-1]
                         dep = next(deps, None)
                         if dep is None:
                             stack.pop()
                             path.pop()
                             state[name] = 2
                             order.append(name)
                         elif state.get(dep) == 1:
                             raise CycleError(path[path.index(dep):] + [dep])
                         elif state.get(dep) != 2:
                             state[dep] = 1
                             stack.append((dep, iter(graph.get(dep, []))))
                             path.append(dep)
                 return order
             ''')},
         suite='hard', tags=('bug', 'fix', 'graph', 'recursion', 'cycle', 'algorithm', 'ошибка', 'граф')),

    Task('hard-thread-counter', 'bugfix', 'Счётчик теряет обновления в потоках',
         'Счётчик в stats.py теряет обновления, когда его увеличивают из нескольких потоков. Исправь, интерфейс '
         'не меняй.',
         {'stats.py': _d('''
              import time


              class Counter:
                  def __init__(self):
                      self.values = {}

                  def increment(self, key, by=1):
                      current = self.values.get(key, 0)
                      time.sleep(0)
                      self.values[key] = current + by

                  def get(self, key):
                      return self.values.get(key, 0)

                  def snapshot(self):
                      return dict(self.values)
              ''')},
         check=_d('''
             import threading
             from stats import Counter
             c = Counter()
             def work():
                 for _ in range(3000):
                     c.increment("hits")
                     c.increment("bytes", 2)
             threads = [threading.Thread(target=work) for _ in range(8)]
             [t.start() for t in threads]; [t.join() for t in threads]
             assert c.get("hits") == 24000, c.get("hits")
             assert c.snapshot() == {"hits": 24000, "bytes": 48000}
             assert c.get("none") == 0
             '''),
         solution={'stats.py': _d('''
             import threading
             import time


             class Counter:
                 def __init__(self):
                     self.values = {}
                     self._lock = threading.Lock()

                 def increment(self, key, by=1):
                     with self._lock:
                         current = self.values.get(key, 0)
                         time.sleep(0)
                         self.values[key] = current + by

                 def get(self, key):
                     with self._lock:
                         return self.values.get(key, 0)

                 def snapshot(self):
                     with self._lock:
                         return dict(self.values)
             ''')},
         suite='hard', tags=('bug', 'fix', 'thread', 'concurrency', 'lock', 'race', 'ошибка', 'поток')),

    Task('hard-migrate-config', 'data', 'Миграция конфигов по спецификации',
         'Реализуй migrate(cfg) в migrate.py по MIGRATION.md и переведи все файлы configs/*.json на версию 2 '
         '(на месте). Файлы, уже имеющие version 2, не трогай.',
         {'MIGRATION.md': _d('''
              # Config v1 -> v2

              - `version` becomes 2.
              - `db_host` and `db_port` move into `database: {"host": ..., "port": ...}`; port is an integer
                (v1 sometimes stores it as a string).
              - `debug` ("yes"/"no" or true/false) becomes a boolean `debug`.
              - `workers` defaults to 4 when missing.
              - every other key is kept unchanged.
              - migrating a v2 config returns it unchanged.
              '''),
          'migrate.py': _stub('migrate'),
          'configs/a.json': '{"version": 1, "db_host": "db1", "db_port": "5432", "debug": "yes", "name": "a"}\n',
          'configs/b.json': '{"version": 1, "db_host": "db2", "db_port": 6543, "debug": false, "workers": 8}\n',
          'configs/c.json': '{"version": 2, "database": {"host": "x", "port": 1}, "debug": true, "workers": 2}\n'},
         check=_d('''
             import json
             from migrate import migrate
             assert migrate({"version": 1, "db_host": "h", "db_port": "1", "debug": "no", "z": [1]}) == \\
                 {"version": 2, "database": {"host": "h", "port": 1}, "debug": False, "workers": 4, "z": [1]}
             v2 = {"version": 2, "database": {"host": "q", "port": 2}, "debug": True, "workers": 1}
             assert migrate(dict(v2)) == v2
             load = lambda n: json.load(open("configs/%s.json" % n, encoding="utf-8"))
             assert load("a") == {"version": 2, "database": {"host": "db1", "port": 5432}, "debug": True, "workers": 4, "name": "a"}
             assert load("b") == {"version": 2, "database": {"host": "db2", "port": 6543}, "debug": False, "workers": 8}
             assert open("configs/c.json", encoding="utf-8").read() == '{"version": 2, "database": {"host": "x", "port": 1}, "debug": true, "workers": 2}\\n'
             '''),
         solution={
             'migrate.py': _d('''
                 import glob
                 import json


                 def migrate(cfg):
                     if cfg.get("version") == 2:
                         return cfg
                     out = {k: v for k, v in cfg.items() if k not in ("version", "db_host", "db_port", "debug")}
                     out["version"] = 2
                     out["database"] = {"host": cfg.get("db_host"), "port": int(cfg.get("db_port"))}
                     debug = cfg.get("debug", False)
                     out["debug"] = debug if isinstance(debug, bool) else str(debug).lower() == "yes"
                     out.setdefault("workers", 4)
                     return out


                 if __name__ == "__main__":
                     for path in glob.glob("configs/*.json"):
                         cfg = json.load(open(path, encoding="utf-8"))
                         if cfg.get("version") != 2:
                             json.dump(migrate(cfg), open(path, "w", encoding="utf-8"))
                 '''),
             'configs/a.json': '{"version": 2, "database": {"host": "db1", "port": 5432}, "debug": true, "workers": 4, "name": "a"}\n',
             'configs/b.json': '{"version": 2, "database": {"host": "db2", "port": 6543}, "debug": false, "workers": 8}\n'},
         suite='hard', tags=('data', 'json', 'migration', 'spec', 'multi-file', 'данные', 'миграц')),

    Task('hard-dedupe-perf', 'perf', 'Ускорить поиск дубликатов',
         'find_duplicates в dupes.py слишком медленная на больших списках (сотни тысяч элементов). Ускорь её; '
         'результат и порядок должны остаться прежними.',
         {'dupes.py': _d('''
              def find_duplicates(items):
                  """Values that occur more than once, each once, in the order of their SECOND occurrence."""
                  seen, result = [], []
                  for item in items:
                      if item in seen and item not in result:
                          result.append(item)
                      seen.append(item)
                  return result
              ''')},
         check=_d('''
             import random, time
             from dupes import find_duplicates as f
             assert f([3, 1, 3, 2, 1, 3]) == [3, 1]
             assert f(["b", "a", "a", "b"]) == ["a", "b"]
             assert f([]) == [] and f([1, 2]) == []
             random.seed(7)
             data = [random.randrange(150000) for _ in range(200000)]
             started = time.perf_counter()
             result = f(data)
             took = time.perf_counter() - started
             assert took < 2.0, "too slow: %.1f s" % took
             seen, second = set(), []
             for x in data:
                 if x in seen and x not in second:
                     second.append(x)
                 seen.add(x)
                 if len(second) > 50:
                     break
             assert result[:50] == second[:50]
             '''),
         solution={'dupes.py': _d('''
             def find_duplicates(items):
                 seen, reported, result = set(), set(), []
                 for item in items:
                     if item in seen:
                         if item not in reported:
                             reported.add(item)
                             result.append(item)
                     else:
                         seen.add(item)
                 return result
             ''')},
         suite='hard', tags=('perf', 'performance', 'speed', 'algorithm', 'complexity', 'скорость', 'ускор')),

    Task('hard-compat-alias', 'rule', 'Переименование с сохранением совместимости',
         'Переименуй функцию fetchData в fetch_data в api.py, следуя правилам проекта.',
         {'CONTRIBUTING.md': _d('''
              # Rules

              - Public functions are never removed or renamed silently. When a public function is renamed, the old
                name stays as a thin alias that emits `DeprecationWarning` (via warnings.warn, stacklevel=2) and
                calls the new one.
              - Add a line to CHANGELOG.md under "## Unreleased" for every public change.
              '''),
          'CHANGELOG.md': '# Changelog\n\n## Unreleased\n\n## 1.0.0\n\n- First release.\n',
          'api.py': _d('''
              def fetchData(url, retries=3):
                  """Fetch a resource (stub)."""
                  return {"url": url, "retries": retries}
              ''')},
         check=_d('''
             import warnings
             import api
             assert api.fetch_data("u", retries=1) == {"url": "u", "retries": 1}
             with warnings.catch_warnings(record=True) as caught:
                 warnings.simplefilter("always")
                 assert api.fetchData("v") == {"url": "v", "retries": 3}
             assert any(issubclass(w.category, DeprecationWarning) for w in caught), caught
             log = open("CHANGELOG.md", encoding="utf-8").read()
             unreleased = log.split("## Unreleased", 1)[1].split("## 1.0.0", 1)[0]
             assert "fetch_data" in unreleased, unreleased
             '''),
         solution={
             'api.py': _d('''
                 import warnings


                 def fetch_data(url, retries=3):
                     """Fetch a resource (stub)."""
                     return {"url": url, "retries": retries}


                 def fetchData(*args, **kwargs):
                     warnings.warn("fetchData is deprecated, use fetch_data", DeprecationWarning, stacklevel=2)
                     return fetch_data(*args, **kwargs)
                 '''),
             'CHANGELOG.md': '# Changelog\n\n## Unreleased\n\n- Renamed fetchData to fetch_data (old name deprecated).\n\n## 1.0.0\n\n- First release.\n'},
         suite='hard', tags=('rule', 'rules', 'rename', 'compatibility', 'deprecation', 'changelog', 'правил')),

    Task('hard-business-days', 'bugfix', 'Рабочие дни между датами',
         'business_days в calendar_tools.py считает неверно. Исправь по её docstring.',
         {'calendar_tools.py': _d('''
              from datetime import timedelta


              def business_days(start, end, holidays=()):
                  """Working days (Mon–Fri, not in `holidays`) from `start` to `end`, both included.
                  If end is before start the answer is 0."""
                  days = (end - start).days
                  return days - (days // 7) * 2
              ''')},
         check=_d('''
             from datetime import date
             from calendar_tools import business_days as b
             assert b(date(2026, 12, 7), date(2026, 12, 11)) == 5
             assert b(date(2026, 12, 5), date(2026, 12, 6)) == 0
             assert b(date(2026, 12, 4), date(2026, 12, 7)) == 2
             assert b(date(2026, 12, 1), date(2026, 12, 31), holidays={date(2026, 12, 31), date(2026, 12, 26)}) == 22
             assert b(date(2026, 12, 9), date(2026, 12, 9)) == 1
             assert b(date(2026, 12, 10), date(2026, 12, 1)) == 0
             '''),
         solution={'calendar_tools.py': _d('''
             from datetime import timedelta


             def business_days(start, end, holidays=()):
                 count, day = 0, start
                 holidays = set(holidays)
                 while day <= end:
                     if day.weekday() < 5 and day not in holidays:
                         count += 1
                     day += timedelta(days=1)
                 return count
             ''')},
         suite='hard', tags=('bug', 'fix', 'date', 'calendar', 'edge', 'docstring', 'ошибка', 'дата')),

    Task('hard-toc-fences', 'bugfix', 'Оглавление Markdown видит заголовки в коде',
         'toc() в mdtoc.py добавляет в оглавление строки, которые на самом деле внутри блоков кода. Исправь, '
         'остальное поведение сохрани.',
         {'mdtoc.py': _d('''
              import re


              def slug(title):
                  return re.sub(r"[^\\w-]", "", title.strip().lower().replace(" ", "-"))


              def toc(markdown):
                  """'- [Title](#slug)' lines for ## and ### headings (### indented by two spaces)."""
                  lines = []
                  for line in markdown.splitlines():
                      match = re.match(r"^(#{2,3}) (.+)$", line)
                      if match:
                          indent = "  " if len(match.group(1)) == 3 else ""
                          lines.append("%s- [%s](#%s)" % (indent, match.group(2), slug(match.group(2))))
                  return "\\n".join(lines)
              ''')},
         check=_d('''
             from mdtoc import toc
             doc = "# T\\n## Setup\\n```bash\\n## not a heading\\n```\\n### Linux\\n~~~\\n### nope\\n~~~\\n````md\\n```\\n## inner\\n```\\n````\\n## Use it\\n"
             assert toc(doc) == "- [Setup](#setup)\\n  - [Linux](#linux)\\n- [Use it](#use-it)", toc(doc)
             assert toc("## A\\n    ## indented code is not a heading?\\n") == "- [A](#a)"
             '''),
         solution={'mdtoc.py': _d('''
             import re


             def slug(title):
                 return re.sub(r"[^\\w-]", "", title.strip().lower().replace(" ", "-"))


             def toc(markdown):
                 lines, fence = [], None
                 for line in markdown.splitlines():
                     opener = re.match(r"^(`{3,}|~{3,})", line)
                     if fence is None and opener:
                         fence = opener.group(1)
                         continue
                     if fence is not None:
                         if re.match(r"^" + re.escape(fence[0]) + "{" + str(len(fence)) + ",}\\\\s*$", line):
                             fence = None
                         continue
                     match = re.match(r"^(#{2,3}) (.+)$", line)
                     if match:
                         indent = "  " if len(match.group(1)) == 3 else ""
                         lines.append("%s- [%s](#%s)" % (indent, match.group(2), slug(match.group(2))))
                 return "\\n".join(lines)
             ''')},
         suite='hard', tags=('bug', 'fix', 'markdown', 'parse', 'regex', 'edge', 'ошибка', 'разбор')),

    Task('hard-long-file-edit', 'bugfix', 'Правка в длинном файле с повторами',
         'В units.py функция yards_to_feet возвращает неверное значение. Исправь только её.',
         {'units.py': _units_module(bug=True)},
         check=_d('''
             import units
             assert units.yards_to_feet(2) == 6
             assert units.double_0(5) == 10 and units.double_59(5) == 10 and units.double_29(1) == 2 and units.double_30(1) == 2
             src = open("units.py", encoding="utf-8").read()
             assert src.count("return value * 2\\n") == 60, "other functions were changed"
             '''),
         solution={'units.py': _units_module(bug=False)},
         suite='hard', tags=('bug', 'fix', 'edit', 'long', 'file', 'unique', 'ошибка', 'правк')),

    Task('hard-explain-failure', 'read', 'Объяснить, почему падает тест',
         'Запусти тесты (python -m unittest) и объясни, какой тест падает и почему. Ничего не меняй.',
         {'shop.py': _d('''
              def price_with_vat(net, rate=0.2):
                  return round(net * (1 + rate), 2)


              def basket_total(items):
                  return sum(price_with_vat(net) * qty for net, qty in items)
              '''),
          'test_shop.py': _d('''
              import unittest

              from shop import basket_total, price_with_vat


              class Shop(unittest.TestCase):
                  def test_vat(self):
                      self.assertEqual(price_with_vat(10), 12.0)

                  def test_basket_rounding(self):
                      self.assertEqual(basket_total([(0.1, 3), (2.35, 1)]), 3.18)
              ''')},
         answer=(r'test_basket_rounding', r'(округл|rounding|float|плава|3[.,]1799|3[.,]18)'),
         unchanged=True,
         solution_answer=('Падает test_basket_rounding: basket_total не округляет сумму, и из-за float получается '
                          '3.1799999999999997 вместо 3.18.'),
         suite='hard', tags=('read', 'test', 'tests', 'explain', 'float', 'чтение', 'тест', 'объясн')),
)
