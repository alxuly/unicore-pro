""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

FILE_BYTES = 40_000
FILES_BYTES = 120_000
ANSWER_TOKENS = 3000
TIMEOUT = 600

_team: list = []                 # the last --status: [{route, role, name, about, alias, port, state, price_hr, gpu}]
_lock = threading.Lock()



def _package():
    from .handoff import _candidate
    package = _candidate()
    return package if (package / 'cli.py').is_file() else None


def command(words):
    ""
    package = _package()
    if package is None:
        return None
    import importlib.util
    if all(importlib.util.find_spec(name) is not None for name in ('typer', 'rich', 'questionary', 'httpx')):
        bootstrap = ('import sys, importlib.util; p=sys.argv[1]; s=importlib.util.spec_from_file_location("host",'
                     'p+"/__init__.py",submodule_search_locations=[p]); m=importlib.util.module_from_spec(s); '
                     'sys.modules["host"]=m; s.loader.exec_module(m); from host.cli import app; '
                     'sys.argv=["host"]+sys.argv[2:]; app()')
        return [sys.executable, '-I', '-B', '-c', bootstrap, str(package), *words]
    root = package.parents[2]
    if os.path.isfile('/etc/alpine-release') and (root / 'app' / 'alpine.sh').is_file():
        return ['env', 'UNICORE_APP=host', 'sh', str(root / 'app' / 'alpine.sh'), *words]
    launcher = root / 'host' / 'host'
    if os.name == 'posix' and launcher.is_file():
        return ['bash', str(launcher), *words]
    return None


def read_team(timeout=90):
    ""
    argv = command(['office-attach', '--status'])
    if argv is None:
        return []
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return list(_team)
    for line in reversed((done.stdout or '').splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            members = [m for m in data.get('members', []) if isinstance(m, dict) and m.get('route')]
            with _lock:
                _team[:] = members
            return members
    return list(_team)


def team():
    with _lock:
        return [dict(m) for m in _team]


def ready():
    return [m for m in team() if m.get('state', 'ready') == 'ready' and m.get('port')]


def price():
    return sum(float(m.get('price_hr') or 0) for m in team())


# ------------------------------------------------------------------ what the main model knows

def note():
    """The system-prompt note while the office is on (mode_tools.request_note adds it; never stored)."""
    members = ready()
    if not members:
        return None
    lines = ['# HOST office is on',
             'The person switched this session to the HOST office: you stay the main model and do the work; beside '
             'you run small models on RunPod pods of their own. Use them when they really help, not for trivia.']
    for member in members:
        kind = 'expert (advice only: ask_expert)' if member['role'] == 'expert' else 'helper (does a sub-task, returns code or text: ask_helper)'
        lines.append('- ' + member['name'] + ' — ' + kind + (': ' + member['about'] if member.get('about') else ''))
    lines.append('They see only what you pass in the question and in `files`; they cannot run tools or change files. '
                 'You check and apply their work yourself. Each call costs the person time on a paid pod.')
    return '\n'.join(lines)


# ------------------------------------------------------------------ the tools

def _member(name, role):
    wanted = str(name or '').strip().lower()
    members = [m for m in ready() if m['role'] == role]
    for member in members:
        if wanted in (member['name'].lower(), member['route'].lower(), member['route'][2:].lower()):
            return member
    if len(members) == 1 and not wanted:
        return members[0]
    return None


def _files(core, names):
    from .tools import ToolError
    parts, total = [], 0
    for name in list(names or [])[:12]:
        try:
            path = core._path(str(name))
            data = Path(path).read_bytes()[:FILE_BYTES]
        except (ToolError, OSError, ValueError) as exc:
            parts.append('--- ' + str(name) + ' (не прочитан: ' + str(exc)[:80] + ')')
            continue
        if total + len(data) > FILES_BYTES:
            parts.append('--- ' + str(name) + ' (не поместился)')
            continue
        total += len(data)
        parts.append('--- ' + str(name) + '\n' + data.decode('utf-8', errors='replace'))
    return '\n'.join(parts)


def _ask(member, system, text):
    import httpx
    body = {'model': member.get('alias') or member['route'], 'max_tokens': ANSWER_TOKENS, 'stream': False,
            'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': text}]}
    url = 'http://127.0.0.1:%d/v1/chat/completions' % int(member['port'])
    response = httpx.post(url, json=body, timeout=httpx.Timeout(TIMEOUT, connect=15.0))
    response.raise_for_status()
    data = response.json()
    message = ((data.get('choices') or [{}])[0].get('message') or {})
    return str(message.get('content') or '').strip()


def _tool(core, role):
    from .tools import _dumps

    def handler(args):
        member = _member(args.get('name'), role)
        if member is None:
            names = ', '.join(m['name'] for m in ready() if m['role'] == role) or 'никого'
            return _dumps({'ok': False, 'error': {'code': 'unknown_member',
                                                  'message': 'No such %s. Available: %s' % (role, names)}})
        question = str(args.get('question') or args.get('task') or '').strip()
        if not question:
            return _dumps({'ok': False, 'error': {'code': 'invalid_arguments', 'message': 'Empty question'}})
        attached = _files(core, args.get('files'))
        if role == 'expert':
            system = ('Ты — эксперт «%s» в офисе HOST. Чем помогаешь: %s. Ты только советуешь: отвечай по делу, '
                      'опираясь на присланные файлы; ничего не выдумывай про то, чего не видишь.'
                      % (member['name'], member.get('about') or 'советы по задаче'))
        else:
            system = ('Ты — помощник «%s» в офисе HOST. Чем помогаешь: %s. Сделай подзадачу и верни результат '
                      'целиком: готовый код (файл целиком или точный фрагмент с указанием, куда), текст или список. '
                      'Главный агент проверит и применит сам.' % (member['name'], member.get('about') or 'подзадачи'))
        try:
            answer = _ask(member, system, question + ('\n\nФайлы:\n' + attached if attached else ''))
        except Exception as exc:  # noqa: BLE001 - the pod may be gone or still loading
            return _dumps({'ok': False, 'error': {'code': 'member_unreachable',
                                                  'message': member['name'] + ' не ответил: ' + str(exc)[:200]}})
        return _dumps({'ok': True, 'member': member['name'], 'role': role, 'answer': answer or '(пустой ответ)'})
    return handler


def register(core):
    """ask_expert / ask_helper on the session's tools (once); they answer only while the team has such members."""
    from .tools import _schema
    names = {schema['function']['name'] for schema in core.schemas()}
    files = {'type': 'array', 'items': {'type': 'string', 'maxLength': 4096}, 'maxItems': 12}
    if 'ask_expert' not in names:
        core.add_tool(_schema('ask_expert', 'HOST office: ask an expert (a small model on its own pod) for advice. '
                              'It sees only the question and the files you pass (project paths).',
                              {'name': {'type': 'string', 'maxLength': 64}, 'question': {'type': 'string', 'maxLength': 20000},
                               'files': files}, ['question']), _tool(core, 'expert'))
    if 'ask_helper' not in names:
        core.add_tool(_schema('ask_helper', 'HOST office: give a helper (a small model on its own pod) a sub-task; '
                              'it returns code or text that you check and apply yourself. Pass the files it needs.',
                              {'name': {'type': 'string', 'maxLength': 64}, 'task': {'type': 'string', 'maxLength': 20000},
                               'files': files}, ['task']), _tool(core, 'helper'))


# ------------------------------------------------------------------ the interface

def open_window(tui):
    ""
    if tui.state.busy or tui.pending is not None:
        tui.notice('Дождитесь конца ответа: HOST займёт этот терминал на время выбора.'); return False
    if command(['office-attach']) is None:
        tui.notice('HOST не найден рядом с [unicore] (или нет его библиотек): /host office работает из '
                   'комплекта HOST w/ [unicore].'); return False
    from prompt_toolkit.layout import HSplit
    from prompt_toolkit.widgets import Label
    from .tui import button, dialog
    members = team()
    lines = ['Главная модель остаётся вашей: ' + str(getattr(tui, 'model', '') or 'текущая') + '.',
             'Рядом можно поднять маленькие модели на RunPod — у каждой свой под и своя цена в час:', '',
             '  Эксперт — читает то, что ему дадут, и советует. Ничего не меняет.',
             '  Помощник — делает подзадачу и возвращает код или текст; применяет главная.', '']
    if members:
        lines.append('Сейчас в офисе (≈ $%.2f/ч):' % price())
        for member in members:
            lines.append('  ' + member['name'] + ' · ' + ('эксперт' if member['role'] == 'expert' else 'помощник') + ' · '
                         + str(member.get('gpu') or '') + ' · ' + str(member.get('state') or 'ready'))
        lines.append('')
    lines.append('Дальше HOST спросит модель и видеокарту и покажет цену до запуска.')
    buttons = [button('Эксперт', handler=lambda: _add(tui, 'expert')),
               button('Помощник', handler=lambda: _add(tui, 'helper'))]
    if members:
        buttons.append(button('Выключить всех', handler=lambda: _stop(tui)))
    buttons.append(button('Отмена', handler=tui.close_theme_picker))
    tui.picker = dialog(title='HOST офис', body=HSplit([Label('\n'.join(lines))]), buttons=buttons,
                        with_background=False, preferred_width=86)
    tui._picker_floats = tui.picker
    tui.app.layout.focus(buttons[0])
    tui.app.invalidate()
    return True


def _in_terminal(tui, words, after):
    ""
    argv = command(words)
    tui.close_theme_picker()

    async def work():
        import asyncio
        from prompt_toolkit.application import in_terminal
        code = 1
        async with in_terminal():
            print('\n[unicore] → HOST: ' + ' '.join(words) + '\n', flush=True)
            try:
                process = await asyncio.create_subprocess_exec(*argv)
                code = await process.wait()
            except OSError as exc:
                print('HOST не запустился: ' + str(exc), flush=True)
        after(code)
        tui.app.invalidate()
    tui.app.create_background_task(work())


def _add(tui, role):
    def after(code):
        def read():
            members = read_team()
            def show():
                if members:
                    core = tui._core_tools() if callable(getattr(tui, '_core_tools', None)) else None
                    if core is not None:
                        register(core)
                    tui.host_office_on = True
                    names = ', '.join(m['name'] + (' (эксперт)' if m['role'] == 'expert' else ' (помощник)') for m in members)
                    tui.notice('HOST офис включён: ' + names + ' · ≈ $%.2f/ч. Главная модель знает о них со '
                               'следующего сообщения. /host office — добавить или выключить.' % price())
                else:
                    tui.notice('В офисе пока никого: участник не поднят.')
            tui._dispatch(show)
        threading.Thread(target=read, name='unicore-office-team', daemon=True).start()
    _in_terminal(tui, ['office-attach', '--role', role], after)


def _stop(tui):
    def after(code):
        with _lock:
            _team.clear()
        tui.host_office_on = False
        tui.notice('Поды офиса выключены, оплата за них остановлена.' if code == 0 else
                   'Выключение закончилось с ошибкой: проверьте «Поды» в HOST.')
    _in_terminal(tui, ['office-attach', '--stop'], after)


def ask_on_exit():
    """[unicore] closes with members running: ask (in the plain terminal) whether to stop their pods; Enter — stop."""
    members = team()
    if not members:
        return
    names = ', '.join(m['name'] for m in members)
    print('\nHOST офис: работают %s (≈ $%.2f/ч).' % (names, price()), flush=True)
    try:
        answer = input('Выключить их поды? [Д/н] ').strip().lower() if sys.stdin.isatty() else ''
    except (EOFError, KeyboardInterrupt):
        answer = ''
    if answer in ('н', 'n', 'нет', 'no'):
        print('Поды работают дальше. Выключить: /host office → «Выключить всех» или «Поды» в HOST.')
        return
    print('Выключаю…', flush=True)
    print('Поды выключены, оплата остановлена.' if stop_quietly() else
          'Не получилось выключить: проверьте «Поды» в HOST.', flush=True)


def resume(tui):
    """A new window of the same run (another project): the team is still there — give its tools back."""
    if team():
        core = tui._core_tools() if callable(getattr(tui, '_core_tools', None)) else None
        if core is not None:
            register(core)


def stop_quietly():
    argv = command(['office-attach', '--stop'])
    if argv is None:
        return False
    try:
        return subprocess.run(argv, timeout=180, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
