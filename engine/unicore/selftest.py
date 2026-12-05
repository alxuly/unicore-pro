"""/selftest: check [unicore] itself for errors and show one report.

/selftest   runs every built-in test against the scripted local model (no key, no network, nothing of the
            person's sessions or memory touched): fast checks, end-to-end scenarios, the full-screen interface.
/selftest+  the same, then a short live check with the person's real model in a throwaway project: an
            answer, reading a file, an edit, a command — about ten requests. It shows whether this model and
            endpoint really work with the tools, which the scripted model cannot tell.

Also `unicore selftest [--live]` from a terminal, for when the interface itself does not start.
The report is saved to <state>/selftest/last.txt; it never holds a key.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

LOCAL_TIMEOUT = (45 if os.name == 'nt' else 15) * 60      # Windows: the interface scenarios in ConPTY take ~25 min
LIVE_TIMEOUT = 240
_RESULT = re.compile(r'^(tests/\S+::\S+)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b.*?(?:\[\s*(\d+)%\])?\s*$')
_FAILED = re.compile(r'^(FAILED|ERROR)\s+(tests/\S+)(?:\s+-\s+(.*))?$')
_SUMMARY = re.compile(r'=+ (.*?) in ([\d.]+)s')


def tests_dir():
    ""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / 'tests' / 'conftest.py'
        if candidate.is_file() and (parent / 'tests' / 'e2e' / 'mock.py').is_file():
            return parent / 'tests'
    return None


def _free_port():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def _name(nodeid):
    """tests/test_e2e.py::test_scenario[h09_memory_persist] -> h09_memory_persist."""
    inner = re.search(r'\[(.+)\]$', nodeid)
    return inner.group(1) if inner else nodeid.split('::')[-1]


def _has(module):
    try:
        __import__(module)
        return True
    except ImportError:
        return False


def run_local(progress=lambda text: None, include_interface=True):
    """Every built-in test. Returns a dict: ok, passed, failed[(name, reason)], skipped, seconds, note."""
    folder = tests_dir()
    if folder is None:
        return {'ok': None, 'note': 'Встроенные тесты не найдены рядом с программой (это не папка выпуска).'}
    try:
        import pytest  # noqa: F401
    except ImportError:
        return {'ok': None, 'note': 'pytest не установлен. В папке host: uv sync (группа dev ставится по умолчанию).'}
    files = ['tests/test_units.py', 'tests/test_e2e.py'] + (['tests/test_tui.py'] if include_interface else [])
    if os.environ.get('UC_SELFTEST_FILES'):              # the interface test of /selftest itself runs a small part
        files = os.environ['UC_SELFTEST_FILES'].split(os.pathsep)
    command = [sys.executable, '-m', 'pytest', '-v', '--tb=line', '-rfE', '-p', 'no:cacheprovider', *files]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', COLUMNS='1000',     # pytest cuts failure reasons to the width
               UC_E2E_PORT=str(_free_port()),                            # the scripted model's port: never a busy one
               UC_SELFTEST_INNER='1')                                    # the tests do not start /selftest again
    started = time.monotonic()
    passed, skipped, failed, reasons, percent = 0, 0, [], {}, 0
    try:
        process = subprocess.Popen(command, cwd=str(folder.parent), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace', env=env)
    except OSError as exc:
        return {'ok': False, 'note': 'Тесты не запустились: ' + str(exc)}
    timer = threading.Timer(LOCAL_TIMEOUT, process.kill)
    timer.start()
    summary = ''
    try:
        for line in process.stdout:
            line = line.rstrip()
            match = _RESULT.match(line)
            if match:
                outcome = match.group(2)
                if outcome in ('PASSED', 'XFAIL', 'XPASS'):
                    passed += 1
                elif outcome == 'SKIPPED':
                    skipped += 1
                else:
                    failed.append(_name(match.group(1)))
                percent = int(match.group(3) or percent)
                progress('Самопроверка: %d%% · прошло %d%s' % (percent, passed, (' · ошибок %d' % len(failed)) if failed else ''))
                continue
            match = _FAILED.match(line)
            if match:
                reasons[_name(match.group(2))] = (match.group(3) or '').strip()[:700]
            match = _SUMMARY.search(line)
            if match:
                summary = match.group(1)
        process.wait()
    finally:
        timer.cancel()
    seconds = time.monotonic() - started
    if seconds >= LOCAL_TIMEOUT:
        return {'ok': False, 'passed': passed, 'failed': [(name, reasons.get(name, '')) for name in failed], 'skipped': skipped,
                'seconds': seconds, 'note': 'Тесты не уложились в %d минут и остановлены.' % (LOCAL_TIMEOUT // 60)}
    if process.returncode == 3 and not passed:
        return {'ok': None, 'note': 'Тестовый порт оказался занят: повторите /selftest.'}
    note = '' if include_interface else 'Сценарии интерфейса пропущены.'
    if skipped and include_interface:
        note = ('Пропущено: %d (на Windows — то, чему нужны sh и права файлов%s).'
                % (skipped, '' if _has('winpty') else ', и сценарии интерфейса: нет pywinpty, его ставит windows\\CHECK.cmd')
                if os.name == 'nt'
                else 'Пропущено: %d (проверки того, что на этом компьютере не установлено).' % skipped)
    return {'ok': not failed and process.returncode == 0, 'passed': passed, 'skipped': skipped, 'seconds': seconds,
            'failed': [(name, reasons.get(name, '')) for name in failed], 'note': note}


# ------------------------------------------------------------------------------------------------ live

def _launch():
    from .cli import runtime_launch_command
    return runtime_launch_command()


def _git(project, *args):
    from .changes_view import find_git
    git = find_git(project)
    if git:
        subprocess.run([git, '-C', str(project), *args], capture_output=True, timeout=30)


def run_live(config_path, progress=lambda text: None):
    """Four small real tasks in a throwaway project with the person's model. Returns a dict like run_local."""
    from .config import load_profile
    try:
        profile = load_profile(Path(config_path))
    except Exception as exc:  # noqa: BLE001
        return {'ok': None, 'note': 'Профиль модели не читается: ' + str(exc)[:200]}
    if profile.api_key_env and not os.environ.get(profile.api_key_env):
        try:
            from .keystore import load_into_env
            load_into_env(profile.api_key_env)
        except Exception:  # noqa: BLE001
            pass
        if not os.environ.get(profile.api_key_env):
            return {'ok': None, 'note': 'Нет ключа API (%s): живую проверку не начать. /models — ввести ключ.' % profile.api_key_env}
    work = Path(tempfile.mkdtemp(prefix='unicore-selftest-'))
    project, state = work / 'project', work / 'state'
    project.mkdir()
    state.mkdir(mode=0o700)
    (project / 'note.txt').write_text('Заметка для проверки.\nКодовое слово: ЖИРАФ-42\n', encoding='utf-8')
    (project / 'calc.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
    _git(project, 'init', '-q')
    _git(project, 'add', '-A')
    _git(project, '-c', 'user.name=unicore', '-c', 'user.email=unicore@localhost', 'commit', '-qm', 'start')
    printer = json.dumps([sys.executable, '-c', 'print(6*7)'])        # argv as JSON: the same on every system
    steps = [
        ('Ответ модели', 'Ответь ровно одним словом, без пояснений: ПРОВЕРКА', [],
         lambda result, answer: 'ПРОВЕРКА' in answer.upper()),
        ('Чтение файла', 'Прочитай файл note.txt и напиши только кодовое слово из него.', [],
         lambda result, answer: 'ЖИРАФ' in answer.upper()),
        ('Правка файла', 'В файле calc.py замени строку "return a + b" на "return a - b". Больше ничего не меняй и не запускай.',
         ['--allow-write'], lambda result, answer: 'a - b' in (project / 'calc.py').read_text(encoding='utf-8')),
        ('Команда', 'Выполни команду с argv ' + printer + ' и напиши только число, которое она вывела.', ['--allow-command'],
         lambda result, answer: '42' in answer),
    ]
    results, failed, started = [], [], time.monotonic()
    env = dict(os.environ)
    for number, (title, prompt, flags, check) in enumerate(steps, 1):
        progress('Живая проверка: %d из %d · %s' % (number, len(steps), title.lower()))
        command = _launch() + ['--config', str(config_path), '--state-dir', str(state), 'run', '--json', '--project', str(project),
                               '--no-memory', '--no-review', *flags, prompt]
        began = time.monotonic()
        try:
            done = subprocess.run(command, cwd=str(project), capture_output=True, text=True, encoding='utf-8', errors='replace',
                                  timeout=LIVE_TIMEOUT, env=env, stdin=subprocess.DEVNULL)
            output, errors = done.stdout, done.stderr
        except subprocess.TimeoutExpired:
            output, errors = '', 'нет ответа за %d с' % LIVE_TIMEOUT
        seconds = time.monotonic() - began
        result = None
        for line in reversed(output.strip().splitlines()):
            try:
                result = json.loads(line)
                break
            except ValueError:
                continue
        answer = str((result or {}).get('answer') or '')
        try:
            ok = bool(result) and result.get('status') == 'done' and check(result, answer)
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            results.append((title, '%.0f с' % seconds))
        else:
            reason = ((result or {}).get('error') or (result or {}).get('status') or '').__str__()
            if not reason:
                tail = [line for line in errors.strip().splitlines() if line.strip()]
                reason = tail[-1] if tail else 'нет ответа'
            if result and result.get('status') == 'done':
                reason = 'ответ не тот: «' + ' '.join(answer.split())[:120] + '»'
            failed.append((title, reason[:300]))
    shutil.rmtree(work, ignore_errors=True)
    return {'ok': not failed, 'passed': len(results), 'failed': failed, 'steps': results, 'skipped': 0,
            'seconds': time.monotonic() - started, 'model': profile.model, 'note': ''}


# ------------------------------------------------------------------------------------------------ report

def report_lines(local, live=None):
    lines = []
    parts = [part for part in (local, live) if part is not None]
    bad = [part for part in parts if part.get('ok') is False]
    unknown = [part for part in parts if part.get('ok') is None]
    head = ('Найдены ошибки.' if bad else 'Часть проверок не выполнена.' if unknown else 'Ошибок не найдено.')
    lines.append(('class:diff.head bold', head))
    lines.append(('', ''))

    def section(title, part):
        lines.append(('class:diff.head', title))
        if part.get('ok') is None:
            lines.append(('class:diff.head bold', '⚠ ' + part.get('note', 'не выполнено')))
            return
        tail = ' · пропущено %d' % part['skipped'] if part.get('skipped') else ''
        style = 'class:diff.add' if part['ok'] else 'class:diff.del bold'
        lines.append((style, '%s прошло %d · ошибок %d%s · %.0f с' % ('✓' if part['ok'] else '✗', part.get('passed', 0),
                                                                     len(part.get('failed', [])), tail, part.get('seconds', 0))))
        for name, reason in part.get('steps', []):
            lines.append(('class:diff.add', '  ✓ ' + name + ' — ' + reason))
        for name, reason in part.get('failed', []):
            lines.append(('class:diff.del', '  ✗ ' + name + (' — ' + reason if reason else '')))
        if part.get('note'):
            lines.append(('', '  ' + part['note']))
        lines.append(('', ''))
    section('Встроенные тесты (подставная модель, без сети)', local)
    if live is not None:
        section('Живая проверка: ' + str(live.get('model') or 'модель'), live)
    if bad:
        lines.append(('', 'Пришлите этот отчёт разработчику: в нём нет ключей и содержимого ваших проектов.'))
    return lines


def save_report(state_dir, local, live=None):
    if not state_dir:
        return None
    try:
        from . import __version__
        folder = Path(state_dir) / 'selftest'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / 'last.txt'
        text = '[unicore] %s · %s · Python %s · %s\n' % (__version__, time.strftime('%Y-%m-%d %H:%M'), sys.version.split()[0], sys.platform)
        path.write_text(text + '\n'.join(line for _, line in report_lines(local, live)) + '\n', encoding='utf-8')
        os.chmod(path, 0o600)
        return path
    except OSError:
        return None


# ------------------------------------------------------------------------------------------------ entry points

def cli(config_path, state_dir, live=False):
    """`unicore selftest [--live]`: progress on stderr, the report on stdout; 0 when nothing failed."""
    last = ['']

    def progress(text):
        if text != last[0]:
            last[0] = text
            print('\r' + text.ljust(60), end='', file=sys.stderr, flush=True)
    interface = os.name != 'nt' or _has('winpty')      # Windows: windows\CHECK.cmd brings pywinpty (ConPTY)
    local = run_local(progress, include_interface=interface)
    result = run_live(config_path, progress) if live else None
    print('\r' + ' ' * 60 + '\r', end='', file=sys.stderr)
    for _, line in report_lines(local, result):
        print(line)
    saved = save_report(state_dir, local, result)
    if saved:
        print('Отчёт: ' + str(saved))
    return 1 if any(part is not None and part.get('ok') is False for part in (local, result)) else 0


def open_selftest(tui, live=False):
    if tui.picker is not None or tui.state.busy:
        tui.notice('/selftest доступен, когда агент свободен и окна закрыты.')
        return False
    if getattr(tui, '_selftest_running', False):
        tui.notice('Самопроверка уже идёт: прогресс — вверху справа.')
        return False
    tui._selftest_running = True
    tui.notice('Самопроверка запущена: все встроенные тесты' + (' и живая проверка модели (около 10 запросов)' if live else '')
               + '. Около 5–6 минут; можно продолжать читать. Задачи агенту — после неё.'
               + (' В живой проверке модель работает во временной папке, правка файла и одна команда там разрешены без вопроса.'
                  if live else ''))
    state = None
    store = getattr(getattr(tui, 'agent', None), 'store', None)
    if store is not None:
        state = Path(store.path).parent
    config = getattr(tui, 'config_path', None)

    def progress(text):
        tui._dispatch(lambda: tui._toast(text, 30))

    def work():
        try:
            local = run_local(progress, include_interface=os.name != 'nt')
            result = run_live(config, progress) if live and config else None
            if live and not config:
                result = {'ok': None, 'note': 'Профиль модели неизвестен в этом запуске.'}
            saved = save_report(state, local, result)
        except Exception as exc:  # noqa: BLE001 - the check itself must never take the interface down
            local, result, saved = {'ok': False, 'failed': [('самопроверка', type(exc).__name__ + ': ' + str(exc)[:200])],
                                    'passed': 0, 'seconds': 0}, None, None
        tui._dispatch(lambda: show(local, result, saved))

    def show(local, result, saved):
        tui._selftest_running = False
        tui._toast('Самопроверка завершена', 4)
        lines = report_lines(local, result)
        if saved is not None:
            lines.append(('class:hint', 'Отчёт сохранён: %s' % saved))
        if tui.picker is not None or tui.pending is not None or tui.state.busy:
            tui.notice('\n'.join(text for _, text in lines))
            return
        from .tui import button, dialog
        from .changes_view import _Scroller
        report = _Scroller(lines, selectable=False, on_escape=tui.close_theme_picker)
        close = button('Закрыть', handler=tui.close_theme_picker)
        width = max(60, tui.app.output.get_size().columns - 10)
        panel = dialog(title='Самопроверка Unicore', body=report.window, buttons=[close], with_background=True,
                       preferred_width=width)
        tui.picker = panel
        tui._picker_floats = panel      # over the conversation, like the model menu
        tui.app.layout.focus(report.window)
        tui.app.invalidate()

    threading.Thread(target=work, name='unicore-selftest', daemon=True).start()
    return True
