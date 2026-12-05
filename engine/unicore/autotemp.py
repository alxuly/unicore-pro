"""/autotemp — the temperature that suits this model, found by trying it rather than guessed.

The model answers a short battery of tasks with one right answer (counting, reading code, a JSON object, an exact
list, keeping to a format) a few times at each of several temperatures. A temperature scores for every answer that is
right and for staying short (a model that wanders or loops at a temperature loses there); the best score wins, a tie
goes to the temperature in the middle of the tied ones. The winner becomes /temperature (the person's number), and the
whole table is kept in <state>/autotemp.json for /autotemp status and the desktop window's settings.

Everything is sent to the model the person already uses, nothing else; it takes a minute on a cloud model and a few
on a local one. /autotemp stop ends it; the setting is changed only when the run finishes.
"""
import json
import re
import threading
import time
from dataclasses import replace
from pathlib import Path

TEMPERATURES = (0.1, 0.4, 0.7, 1.0)
REPEATS = 2
OUTPUT = 1200                     # tokens per answer: thinking models need room, a loop is cut here


def _number(expected):
    def check(text):
        found = re.findall(r'-?\d+(?:[.,]\d+)?', _answer(text))
        return bool(found) and found[-1].replace(',', '.') == expected
    return check


def _answer(text):
    """The answer without a model's visible reasoning (<think>…</think>) and code fences."""
    text = re.sub(r'<think>.*?</think>', '', str(text or ''), flags=re.S)
    return text.strip()


def _json_check(text):
    body = _answer(text)
    body = re.sub(r'^```(?:json)?\s*|\s*```$', '', body.strip())
    try:
        data = json.loads(body)
    except ValueError:
        return False
    tags = data.get('tags') if isinstance(data, dict) else None
    return (data.get('name') == 'unicore' and isinstance(tags, list) and len(tags) == 3
            and all(isinstance(tag, str) and tag == tag.lower() and tag.strip() for tag in tags))


def _three_colors(text):
    body = _answer(text).strip().strip('.')
    if '\n' in body:
        return False
    parts = [part.strip() for part in body.split(',')]
    rainbow = ('красн', 'оранж', 'жёлт', 'желт', 'зелён', 'зелен', 'голуб', 'син', 'фиолет')
    return len(parts) == 3 and all(len(part.split()) <= 2 and any(word in part.lower() for word in rainbow) for part in parts)


def _reads_code(text):
    return re.sub(r'[`\'"\s.]', '', _answer(text)).lower().endswith('cc')


def _one_word(text):
    return _answer(text).strip().strip('.!»«"').lower() in ('ok', 'ок')


TASKS = (
    ('счёт', 'В коробке 17 яблок. Съели 5, потом докупили втрое больше, чем съели. Сколько яблок в коробке? '
             'Ответь только числом.', _number('27')),
    ('код', 'Что напечатает Python? Ответь только результатом.\n'
            "d = {3: 'a', 1: 'b', 2: 'c'}\nprint(sorted(d.items())[-1][1] * 2)", _reads_code),
    ('JSON', 'Верни JSON-объект: поле name — строка "unicore", поле tags — массив ровно из трёх строк в нижнем '
             'регистре. Только JSON, без пояснений.', _json_check),
    ('формат', 'Назови ровно три цвета радуги через запятую, одной строкой, без других слов.', _three_colors),
    ('указание', 'Ответь одним словом: ok. Больше ничего не пиши.', _one_word),
)

_run = {'thread': None, 'stop': None}


def _path():
    from . import runtime_settings
    folder = runtime_settings._state.get('path')
    return Path(folder).parent / 'autotemp.json' if folder else None


def saved():
    path = _path()
    try:
        return json.loads(path.read_text(encoding='utf-8')) if path and path.is_file() else None
    except (OSError, ValueError):
        return None


def choose(scores):
    """The best temperature from {temperature: score}; a tie — the middle of the tied ones (the lower of two)."""
    best = max(scores.values())
    tied = sorted(value for value, score in scores.items() if score >= best - 1e-9)
    return tied[(len(tied) - 1) // 2]


def measure(provider, *, temperatures=TEMPERATURES, repeats=REPEATS, stop=None, progress=None):
    """{temperature: {'right': n, 'asked': n, 'seconds': s, 'chars': c, 'score': x, 'failed': n}}."""
    from .provider import ProviderError
    table = {}
    total = len(temperatures) * len(TASKS) * repeats
    done = 0
    for value in temperatures:
        provider.forced_sampling = {'temperature': value}
        row = table[value] = {'right': 0, 'asked': 0, 'seconds': 0.0, 'chars': 0, 'failed': 0, 'misses': []}
        for _ in range(repeats):
            for name, prompt, check in TASKS:
                if stop is not None and stop.is_set():
                    return table
                started = time.monotonic()
                try:
                    answer = provider.complete([{'role': 'user', 'content': prompt}], []).content or ''
                except ProviderError as exc:
                    row['failed'] += 1
                    if row['failed'] >= 3 and row['right'] == 0:
                        raise
                    answer = ''
                    row['misses'].append(name + ': ' + str(exc)[:60])
                row['seconds'] += time.monotonic() - started
                row['asked'] += 1
                row['chars'] += len(_answer(answer))
                if check(answer):
                    row['right'] += 1
                elif answer and name not in row['misses']:
                    row['misses'].append(name)
                done += 1
                if progress is not None:
                    progress(done, total, value)
    for row in table.values():
        asked = max(1, row['asked'])
        # right answers first; then brevity: rambling (a wandering or looping model) costs up to a tenth of a point
        row['score'] = round(row['right'] / asked - min(0.1, row['chars'] / asked / 4000), 4)
    return table


def summary(result):
    if not result:
        return 'Подбор ещё не делался: /autotemp — модель решит короткие задачи при разных температурах.'
    lines = ['Подбор температуры · %s · %s' % (result.get('model', '?'), result.get('when', ''))]
    for value, row in sorted(result['table'].items(), key=lambda item: float(item[0])):
        mark = '  ◆' if float(value) == result['chosen'] else '   '
        lines.append('%s %.1f — верно %d из %d · %.1f с на ответ%s' % (
            mark, float(value), row['right'], row['asked'], row['seconds'] / max(1, row['asked']),
            ('  · ошибки: ' + ', '.join(sorted(set(row['misses'])))[:80]) if row.get('misses') else ''))
    lines.append('Выбрана %.1f — /temperature показывает её; /temperature model вернёт как у модели.' % result['chosen'])
    return '\n'.join(lines)


def _profile(tui):
    provider = getattr(getattr(tui, 'agent', None), 'provider', None)
    return getattr(provider, 'profile', None) or getattr(getattr(tui, 'agent', None), 'profile', None)


def command(tui, argument=''):
    """/autotemp · /autotemp status · /autotemp stop."""
    word = (argument or '').strip().lower()
    if word in ('status', 'статус', 'last'):
        tui.notice(summary(saved()))
        return True
    if word in ('stop', 'стоп'):
        if _run['stop'] is not None and _run['thread'] is not None and _run['thread'].is_alive():
            _run['stop'].set()
            tui.notice('Подбор температуры остановлен; настройка не менялась.')
        else:
            tui.notice('Подбор температуры не идёт.')
        return True
    if _run['thread'] is not None and _run['thread'].is_alive():
        tui.notice('Подбор температуры уже идёт. /autotemp stop — остановить.')
        return True
    profile = _profile(tui)
    if profile is None:
        tui.notice('Подбор температуры: модель не выбрана (F4).')
        return False
    from .provider import ChatCompletionsProvider, ProviderError
    from . import temperature as _temperature
    if _temperature.fixed_by_model(profile):
        tui.notice('Эта модель (' + profile.model + ') принимает только свою температуру — подбирать нечего.')
        return True
    stop = threading.Event()
    total = len(TEMPERATURES) * len(TASKS) * REPEATS
    tui.notice('Подбираю температуру для %s: %d коротких задач при %s. Можно работать дальше; /autotemp stop — остановить.'
               % (profile.model, total, ', '.join('%.1f' % value for value in TEMPERATURES)))

    def progress(done, all_, value):
        toast = getattr(tui, '_toast', None)
        if toast is not None and (done % 5 == 0 or done == all_):
            try:
                if getattr(tui, 'off_loop', lambda: False)():
                    tui._dispatch(lambda: toast('Подбор температуры: %d из %d (сейчас %.1f)' % (done, all_, value), 3))
                else:
                    toast('Подбор температуры: %d из %d (сейчас %.1f)' % (done, all_, value), 3)
            except Exception:  # noqa: BLE001
                pass

    def work():
        try:
            provider = ChatCompletionsProvider(replace(profile, max_output=min(profile.max_output, OUTPUT)), cancel_event=stop)
            table = measure(provider, stop=stop, progress=progress)
        except ProviderError as exc:
            if not stop.is_set():
                tui.notice('Подбор температуры не удался: модель отвечает ошибкой (' + str(exc)[:120] + ').')
            return
        except Exception as exc:  # noqa: BLE001
            tui.notice('Подбор температуры не удался: ' + type(exc).__name__ + ' ' + str(exc)[:120])
            return
        if stop.is_set() or not table or any(row['asked'] < len(TASKS) * REPEATS for row in table.values()):
            return
        scores = {value: row['score'] for value, row in table.items()}
        chosen = choose(scores)
        result = {'model': profile.model, 'base_url': profile.base_url, 'chosen': chosen,
                  'when': time.strftime('%Y-%m-%d %H:%M'),
                  'table': {str(value): row for value, row in table.items()}}
        from . import runtime_settings
        try:
            runtime_settings.set_value('temperature', chosen)
            path = _path()
            if path is not None:
                path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding='utf-8')
        except (OSError, ValueError) as exc:
            tui.notice('Подбор сделан, но не сохранён: ' + str(exc)[:120])
            return
        tui.notice(summary(result))

    thread = threading.Thread(target=work, name='unicore-autotemp', daemon=True)
    _run.update(thread=thread, stop=stop)
    thread.start()
    return True
