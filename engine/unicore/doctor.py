"""/doctor: look at everything that makes [unicore] work here, collect it into one report and show it.

/doctor only reads: nothing changes and no chat request is sent (the provider check is the same `/models`
request the model window makes). The report is also saved to state/doctor/last.txt to share when asking
for help; it never holds a key, only whether one is set.

/doctor+ runs the same checks, then lists the fixes it can make. Each fix says exactly what it will change and
runs only when the person ticks it and presses «Применить».
"""
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

ICONS = {'ok': '✓', 'warn': '⚠', 'fail': '✗', 'info': '·'}
STYLES = {'ok': 'class:diff.add', 'warn': 'class:diff.head bold', 'fail': 'class:diff.del bold', 'info': ''}


@dataclass
class Check:
    title: str
    status: str                 # ok | warn | fail | info
    detail: str
    advice: str = ''
    fixes: list = field(default_factory=list)      # fix ids that /doctor+ offers for this finding


@dataclass
class Fix:
    id: str
    title: str
    effect: str                 # exactly what will change
    safe: bool = True           # ticked by default in /doctor+


def _gb(value):
    return ('%.1f ГБ' % (value / 1024 ** 3)) if value >= 1024 ** 3 else ('%d МБ' % max(1, value // 1024 ** 2))


def _tools_folder():
    from .diagnostics import tools_home
    path = str(tools_home())
    home = str(Path.home())
    return '~' + path[len(home):] if path.startswith(home) else path


def _state_dir(tui):
    """The state folder of this run. Without a model there is no agent (and no store): the folder still comes from
    the interface or the arguments — before, «Свой сервер llama.cpp» said «Нет папки состояния» exactly when it was
    needed, before the first model (3.12)."""
    store = getattr(getattr(tui, 'agent', None), 'store', None)
    if store is not None and getattr(store, 'path', None):
        return Path(store.path).parent
    for place in (getattr(getattr(getattr(tui, 'terminal', None), 'ui', None), 'state_dir', None),
                  getattr(getattr(tui, 'args', None), 'state_dir', None)):
        if place:
            return Path(place).expanduser()
    return None


def _profile(tui):
    provider = getattr(getattr(tui, 'agent', None), 'provider', None)
    return getattr(provider, 'profile', None)


def _git(project, *args, timeout=8):
    from .changes_view import find_git
    git = find_git(project)
    if not git:
        return None
    try:
        done = subprocess.run([git, '-C', str(project), '-c', 'core.fsmonitor=false', *args], capture_output=True,
                              text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env=dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0'))
    except (OSError, subprocess.SubprocessError):
        return None
    return done


# ------------------------------------------------------------------------------------------------ checks

def check_version():
    from . import __version__
    python = '.'.join(map(str, sys.version_info[:3]))
    system = {'Darwin': 'macOS', 'Windows': 'Windows', 'Linux': 'Linux'}.get(platform.system(), platform.system())
    if sys.version_info < (3, 12):
        return Check('Версия', 'fail', 'Unicore %s · Python %s · %s' % (__version__, python, system),
                     'Нужен Python 3.12 или новее: запускайте через UNICORE.command — он ставит нужный сам.')
    return Check('Версия', 'ok', 'Unicore %s · Python %s · %s %s' % (__version__, python, system, platform.machine()))


def check_install():
    from .self_patch import manifest_matches
    bundled = Path(__file__).resolve().parent.parent
    try:
        same = manifest_matches(bundled)
    except Exception:  # noqa: BLE001
        same = False
    if same:
        return Check('Файлы программы', 'ok', 'совпадают с выпуском (manifest.json)')
    return Check('Файлы программы', 'warn', 'файлы Unicore отличаются от manifest.json',
                 'Если вы правили их вручную: python host/scripts/update_manifest.py. Иначе /self patch откажет.')


def check_profile(tui):
    profile = _profile(tui)
    if profile is None:
        return Check('Модель', 'fail', 'модель не подключена', 'Выберите модель: /models (F4).')
    return Check('Модель', 'ok', '%s · %s · окно %dk · ответ до %d токенов · параллельно %d'
                 % (profile.model, profile.base_url, profile.context_window // 1024, profile.max_output, profile.slots))


def check_key(tui):
    profile = _profile(tui)
    if profile is None:
        return None
    if not profile.api_key_env:
        return Check('Ключ API', 'info', 'профиль без ключа (локальный сервер)')
    value = os.environ.get(profile.api_key_env, '')
    if not value:
        return Check('Ключ API', 'fail', 'переменная %s пуста' % profile.api_key_env,
                     'Введите ключ: /models → «Ввести ключ». Он хранится в связке ключей системы, не в файлах.')
    from .keystore import valid_key
    if not valid_key(value):
        return Check('Ключ API', 'fail', 'в ключе недопустимые символы (пробел, кириллица или перенос строки)',
                     'Введите ключ заново: /models → «Заменить ключ».')
    return Check('Ключ API', 'ok', 'задан (%s), %d символов' % (profile.api_key_env, len(value)))


def check_network(tui, timeout=6.0):
    profile = _profile(tui)
    if profile is None:
        return None
    from .model_catalog import fetch_models, CatalogError
    key = os.environ.get(profile.api_key_env, '') if profile.api_key_env else ''
    result = {}

    def probe():
        started = time.monotonic()
        try:
            models = fetch_models(profile.base_url, key, timeout=timeout)
            result['models'] = models
        except CatalogError as exc:
            result['error'] = str(exc)
        except Exception as exc:  # noqa: BLE001
            result['error'] = 'проверка не удалась: ' + type(exc).__name__
        result['ms'] = int((time.monotonic() - started) * 1000)
    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(timeout + 2)
    if 'models' in result:
        listed = profile.model in result['models']
        from . import wsl_net
        moved = ''.join(' · WSL: %s не отвечает, соединение идёт на %s' % pair for pair in sorted(wsl_net.moved.items()))
        return Check('Связь с сервером модели', 'ok' if listed else 'warn',
                     'отвечает за %d мс, моделей в списке: %d; ваша %s' % (result['ms'], len(result['models']),
                                                                          'есть' if listed else 'НЕ найдена') + moved,
                     '' if listed else 'Проверьте имя модели: /models.')
    if 'error' in result:
        return Check('Связь с сервером модели', 'fail', result['error'], 'Проверьте интернет, VPN и ключ; затем /doctor ещё раз.')
    return Check('Связь с сервером модели', 'fail', 'нет ответа за %d с' % int(timeout), 'Проверьте интернет или VPN.')


def check_window(tui, state):
    profile = _profile(tui)
    if profile is None or state is None:
        return None
    from .context_limits import learned
    limit = learned(state, profile.base_url, profile.model)
    if limit and limit < profile.context_window:
        return Check('Окно модели', 'info', 'сервер принимает не больше %dk токенов (в профиле %dk): Unicore уже учитывает это'
                     % (limit // 1024, profile.context_window // 1024),
                     'Если сервер обновили и окно выросло — сбросьте выученный предел.', fixes=['reset_window'])
    from .context_limits import chosen
    mine = chosen(state, profile.base_url, profile.model)
    if mine:
        return Check('Окно модели', 'ok', '%dk токенов — задано вами (/window); сервер ни разу не отказывал из-за длины' % (mine // 1024))
    return Check('Окно модели', 'ok', '%dk токенов; сервер ни разу не отказывал из-за длины · задать своё: /window 512k' % (profile.context_window // 1024))


def check_journal(blocked):
    if blocked is None:
        return None
    if blocked:
        return Check('Журнал действий', 'warn', 'есть действие с неизвестным исходом: новые задачи ждут разбора',
                     'Откройте разбор: /recover.', fixes=['recover'])
    return Check('Журнал действий', 'ok', 'незавершённых действий нет')


def check_git(tui):
    from .changes_view import find_git
    if not find_git(tui.project):
        advice = ('Установите Git for Windows (git-scm.com).' if os.name == 'nt' else 'Установите git (на Mac: xcode-select --install).')
        return Check('Git', 'fail', 'git не найден: Workflow, /diff и откат разговора по веткам недоступны', advice)
    inside = _git(tui.project, 'rev-parse', '--show-toplevel')
    if inside is None or inside.returncode != 0:
        return Check('Git', 'warn', 'папка проекта не под git: Workflow (исполнители) и /diff работать не будут',
                     'Создать репозиторий с первым коммитом.', fixes=['git_init'])
    head = _git(tui.project, 'rev-parse', '--verify', '-q', 'HEAD')
    if head is None or head.returncode != 0:
        return Check('Git', 'warn', 'репозиторий без коммитов: Workflow не от чего начинать', 'Сделать первый коммит.', fixes=['git_init'])
    from . import platform_compat
    top = inside.stdout.strip()
    if top and not platform_compat.same_place(top, tui.project):
        return Check('Git', 'warn', 'проект открыт в подпапке репозитория (корень: ' + top + '): Workflow работает только из корня',
                     'Запустите [unicore] в корневой папке репозитория — или сделайте эту папку отдельным репозиторием.')
    status = _git(tui.project, 'status', '--porcelain', '--untracked-files=no')
    changed = len([line for line in (status.stdout if status else '').splitlines() if line.strip()])
    return Check('Git', 'ok', 'репозиторий есть; изменённых файлов с последнего коммита: %d (/diff)' % changed)


def check_disk(tui, state):
    rows, worst = [], 'ok'
    for label, path in (('проект', tui.project), ('состояние', state)):
        if path is None:
            continue
        try:
            free = shutil.disk_usage(str(path)).free
        except OSError:
            continue
        status = 'fail' if free < 200 * 1024 ** 2 else 'warn' if free < 1024 ** 3 else 'ok'
        worst = max(worst, status, key=['ok', 'warn', 'fail'].index)
        rows.append('%s: свободно %s' % (label, _gb(free)))
    if not rows:
        return None
    return Check('Место на диске', worst, ' · '.join(rows), '' if worst == 'ok' else 'Освободите место: при нехватке не сохранятся сессии и память.')


def check_state(state):
    if state is None:
        return None
    total, count, loose = 0, 0, []
    for root, dirs, files in os.walk(str(state)):
        for name in files:
            path = os.path.join(root, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            count += 1
            total += info.st_size
            if os.name != 'nt' and info.st_mode & 0o077 and not os.path.islink(path):
                loose.append(path)
            if count > 50000:
                break
    status = 'warn' if loose or total > 2 * 1024 ** 3 else 'ok'
    detail = 'папка %s · %s в %d файлах' % (state, _gb(total), count)
    if loose:
        return Check('Папка состояния', 'warn', detail + ' · доступны другим пользователям: %d файлов' % len(loose),
                     'Закрыть доступ: только владелец (0600/0700).', fixes=['private_state'])
    return Check('Папка состояния', status, detail, 'Папка больше 2 ГБ: старые сессии можно удалить вручную.' if total > 2 * 1024 ** 3 else '')


def check_memory(tui):
    memory = getattr(getattr(tui, 'terminal', None), 'memory', None)
    if memory is None:
        return Check('Память', 'info', 'выключена в этом запуске (Office, управляемая копия или --no-memory)')
    parts, worst = [], 'ok'
    for target, word in (('user', 'о вас'), ('project', 'о проекте')):
        try:
            used, limit = memory.usage(target), memory.limits[target]
        except Exception:  # noqa: BLE001
            return Check('Память', 'fail', 'файлы памяти не читаются', 'Проверьте права папки состояния: /doctor+.')
        share = used * 100 // max(1, limit)
        worst = 'warn' if share >= 80 and worst == 'ok' else worst
        parts.append('%s %d%%' % (word, share))
    try:
        skills = len(memory.skills())
    except Exception:  # noqa: BLE001
        skills = 0
    review = 'ревью после хода включено' if memory.review_enabled() else 'ревью после хода ВЫКЛЮЧЕНО (/memory review on)'
    return Check('Память', worst, ' · '.join(parts) + ' · скиллов: %d · %s' % (skills, review),
                 'Память почти заполнена: попросите агента «сожми память, объедини похожие записи».' if worst == 'warn' else '')


def check_terminal(tui):
    try:
        size = tui.app.output.get_size()
        columns, rows = size.columns, size.rows
    except Exception:  # noqa: BLE001
        columns, rows = shutil.get_terminal_size((80, 24))
    locale = os.environ.get('LC_ALL') or os.environ.get('LC_CTYPE') or os.environ.get('LANG') or ''
    utf8 = 'utf-8' in locale.lower() or 'utf8' in locale.lower() or os.name == 'nt'
    status = 'warn' if columns < 80 or rows < 24 or not utf8 else 'ok'
    advice = []
    if columns < 80 or rows < 24:
        advice.append('Разверните окно терминала (нужно хотя бы 80×24).')
    if not utf8:
        advice.append('Кодировка терминала не UTF-8: русский текст может ломаться (LANG=ru_RU.UTF-8).')
    return Check('Терминал', status, '%d×%d · %s · %s' % (columns, rows, os.environ.get('TERM', '?'), locale or 'локаль не задана'),
                 ' '.join(advice))


def check_code(tui):
    """What checks the code after the agent's edits, per language of this project."""
    core = getattr(tui, '_core_tools', None)
    tools = core() if callable(core) else getattr(getattr(tui, 'agent', None), 'tools', None)
    if getattr(tools, 'diagnostics', None) is None:
        return None                                        # switched off in this run
    from .diagnostics import coverage
    rows = coverage(tui.project)
    if not rows:
        return None
    words = {'full': '%s — %s (типы, имена, импорты)', 'basic': '%s — базовая: %s', 'none': '%s — не проверяется%s'}
    detail = '; '.join(words[level] % (title, checker) for title, level, checker, _, _ in rows)
    weak = [row for row in rows if row[1] != 'full' or row[3]]
    if not weak:
        return Check('Проверка кода после правок', 'ok', detail)
    fixes = [fix for _, _, _, fix, _ in weak if fix]
    advice = ' · '.join(('%s: %s' % (title, how)) for title, _, _, _, how in weak)
    return Check('Проверка кода после правок', 'info', detail,
                 'Полная проверка ловит ошибки типов и вызовов сразу после правки. ' + advice, fixes=fixes)


def check_backups(tui, state):
    """Snapshots of this project and the copies of sessions and memory."""
    if state is None:
        return None
    from . import state_backup
    core = tui._core_tools() if callable(getattr(tui, '_core_tools', None)) else None
    snapshots = getattr(core, 'snapshots', None)
    parts, status, advice = [], 'ok', ''
    if snapshots is None:
        parts.append('снимки проекта выключены')
        status = 'warn'
    elif snapshots.disabled:
        parts.append('снимки проекта не делаются: ' + snapshots.disabled)
        status, advice = 'warn', 'Нужен git (на Mac: xcode-select --install; Windows: winget install Git.Git).'
    else:
        try:
            rows = snapshots.list(1000)
            parts.append('снимков проекта: %d (%s)' % (len(rows), _gb(snapshots.size())) if rows else 'снимков проекта пока нет — первый перед первой правкой')
        except Exception as exc:  # noqa: BLE001
            parts.append('снимки не читаются: ' + str(exc)[:80])
            status = 'warn'
    copies = state_backup.backups(state)
    if copies:
        age = (time.time() - copies[0][1]) / 3600
        parts.append('копия сессий и памяти: %s назад, всего %d' % (('%d ч' % age) if age >= 1 else 'меньше часа', len(copies)))
    else:
        parts.append('копий сессий и памяти ещё нет (первая — в течение минуты после запуска)')
    return Check('Бэкапы', status, '; '.join(parts), advice or 'Список и восстановление: /backup · копия сейчас: /backup state')


def check_windows_network(tui):
    """Windows: a port forwarding rule closed on itself, or a program holding thousands of connections
    (windows_health.py) — what made Unicore and Tailscale fail with WinError 10055 on 24.11."""
    import sys
    if sys.platform != 'win32':
        return None
    from .windows_health import explain, inspect
    try:
        found = inspect()
    except Exception:  # noqa: BLE001
        return None
    text = explain(found)
    from .windows_health import injected, injected_text
    foreign = injected_text(injected())
    if foreign:
        text = (text + '\n' + foreign) if text else foreign
    if not text:
        return Check('Сеть Windows', 'ok', 'соединений TCP: %d; замкнутых правил перенаправления портов нет' % found['total'])
    first, _, rest = text.partition('\n')
    return Check('Сеть Windows', 'fail', first, rest)


def check_rules(tui):
    """The permission rules by pattern (permission_rules.py): how many, and whether the files are readable."""
    rules = getattr(getattr(tui, 'terminal', None), 'permission_rules', None)
    if rules is None:
        return None
    rows = rules.numbered()
    errors = [str(path) + ': ' + text for path, text in rules.errors.items()]
    if errors:
        return Check('Правила разрешений', 'warn', errors[0][:200], 'Исправьте файл или посмотрите /rules.')
    if not rows:
        return Check('Правила разрешений', 'ok', 'правил нет: решает режим (ОБЫЧНЫЙ / YOLO / YOLO+)',
                     'Пример: /rules deny path: .env*  ·  /rules allow command: pytest *')
    counts = {action: sum(1 for row in rows if row[2] == action and row[4]) for action in ('allow', 'ask', 'deny')}
    ignored = sum(1 for row in rows if not row[4])
    text = 'можно: %(allow)d, спрашивать: %(ask)d, запрещено: %(deny)d' % counts
    if ignored:
        text += '; не действуют (разрешения из проекта): %d' % ignored
    return Check('Правила разрешений', 'ok', text, 'Список и правка: /rules')


def check_office(tui):
    profile = _profile(tui)
    if profile is None:
        return None
    free_nvidia = 'integrate.api.nvidia.com' in (profile.base_url or '')
    if free_nvidia and profile.slots > 3:
        return Check('Workflow', 'warn', 'параллельно %d исполнителей на бесплатном NVIDIA (лимит 40 запросов в минуту)' % profile.slots,
                     'Оставьте slots: 3 в профиле, иначе исполнители будут упираться в лимит.')
    return Check('Workflow', 'ok', 'до %d исполнителей параллельно' % profile.slots)


def check_mcp(tui):
    mcp = getattr(getattr(tui, 'terminal', None), 'mcp', None)
    servers = getattr(mcp, 'servers', None) or {}
    if not servers:
        return None
    bad = ['%s: %s' % (name, getattr(server, 'status', '?')) for name, server in servers.items()
           if getattr(server, 'status', '') != 'running']
    if bad:
        return Check('MCP-серверы', 'warn', 'не работают: ' + ', '.join(bad), 'Подробности и перезапуск: /mcp.')
    return Check('MCP-серверы', 'ok', 'работают все: %d' % len(servers))


def run_checks(tui, blocked=None):
    state = _state_dir(tui)
    steps = (check_version, check_install, lambda: check_profile(tui), lambda: check_key(tui), lambda: check_network(tui),
             lambda: check_window(tui, state), lambda: check_journal(blocked), lambda: check_git(tui),
             lambda: check_disk(tui, state), lambda: check_state(state), lambda: check_memory(tui),
             lambda: check_code(tui), lambda: check_backups(tui, state), lambda: check_rules(tui), lambda: check_windows_network(tui), lambda: check_office(tui), lambda: check_mcp(tui), lambda: check_terminal(tui))
    checks = []
    for step in steps:
        try:
            result = step()
        except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
            result = Check('Проверка', 'warn', 'не выполнилась: %s' % type(exc).__name__)
        if result is not None:
            checks.append(result)
    return checks


def report_lines(checks):
    lines = []
    counts = {key: sum(1 for c in checks if c.status == key) for key in ('fail', 'warn', 'ok')}
    head = ('Всё в порядке.' if not counts['fail'] and not counts['warn'] else
            'Проблем: %d · предупреждений: %d · в порядке: %d' % (counts['fail'], counts['warn'], counts['ok']))
    lines.append(('class:diff.head bold', head))
    lines.append(('', ''))
    for check in checks:
        lines.append((STYLES[check.status], '%s %s — %s' % (ICONS[check.status], check.title, check.detail)))
        if check.advice:
            lines.append(('', '    → ' + check.advice))
    return lines


def _wrapped(lines, width):
    """(style, text) rows wrapped to the dialog width; continuation rows are indented under the text."""
    import textwrap
    from prompt_toolkit.utils import get_cwidth
    from .safe_cwidth import install as _install_safe_cwidth
    _install_safe_cwidth()   # width via the stdlib, not wcwidth's native part
    out = []
    for style, text in lines:
        if get_cwidth(text) <= width or width < 20:
            out.append((style, text))
            continue
        indent = ' ' * (len(text) - len(text.lstrip(' ')) + 4)
        for number, piece in enumerate(textwrap.wrap(text, width=width, subsequent_indent=indent,
                                                     break_long_words=True, break_on_hyphens=False)):
            out.append((style, piece))
    return out


def save_report(state, checks):
    if state is None:
        return None
    try:
        folder = Path(state) / 'doctor'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / 'last.txt'
        text = time.strftime('%Y-%m-%d %H:%M') + '\n' + '\n'.join(line for _, line in report_lines(checks)) + '\n'
        path.write_text(text, encoding='utf-8')
        os.chmod(path, 0o600)
        return path
    except OSError:
        return None


# ------------------------------------------------------------------------------------------------ fixes

def available_fixes(tui, checks):
    wanted = []
    for check in checks:
        for fix in check.fixes:
            if fix not in wanted:
                wanted.append(fix)
    catalog = {
        'private_state': Fix('private_state', 'Закрыть доступ к папке состояния',
                             'файлы — права 0600, папки — 0700 (только вы); содержимое не меняется'),
        'reset_window': Fix('reset_window', 'Сбросить выученный предел окна модели',
                            'удалить запись об отказе сервера из model-windows.json; при новом отказе предел выучится снова', safe=False),
        'git_init': Fix('git_init', 'Создать git-репозиторий и первый коммит',
                        'git init (если нужно), git add -A, git commit «Начальное состояние»; файлы проекта не меняются. '
                        'Не выполнится, если среди файлов есть похожие на секреты и они не в .gitignore', safe=False),
        'python_checker': Fix('python_checker', 'Поставить полную проверку Python (basedpyright + ruff)',
                              'скачать из PyPI около 300 МБ в ' + _tools_folder() + '; проект и [unicore] не меняются; '
                              'нужен интернет, 2–4 минуты', safe=False),
        'ts_checker': Fix('ts_checker', 'Поставить полную проверку JavaScript/TypeScript (typescript-language-server)',
                          'npm скачает около 30 МБ в ' + _tools_folder() + ' (скрипты пакетов не запускаются); проект не меняется; '
                          'нужны Node.js и интернет', safe=False),
        'recover': Fix('recover', 'Открыть разбор журнала (/recover)', 'откроется окно разбора; решение примете там', safe=True),
    }
    return [catalog[fix] for fix in wanted if fix in catalog]


_SECRETS = ('.env', '.env.local', 'id_rsa', 'id_ed25519', '.secrets.json', 'credentials.json', 'admin.pass')


def apply_fix(tui, fix_id):
    state = _state_dir(tui)
    if fix_id == 'private_state' and state is not None:
        changed = 0
        for root, dirs, files in os.walk(str(state)):
            for name in dirs + files:
                path = os.path.join(root, name)
                try:
                    if os.path.islink(path):
                        continue
                    mode = os.lstat(path).st_mode
                    if mode & 0o077:
                        os.chmod(path, 0o700 if os.path.isdir(path) else 0o600)
                        changed += 1
                except OSError:
                    continue
        return 'Права исправлены: %d' % changed
    if fix_id == 'reset_window' and state is not None:
        from .context_limits import choose, chosen, learned
        profile = _profile(tui)
        try:
            if learned(state, profile.base_url, profile.model) is None:
                return 'Выученного предела не было'
            choose(state, profile.base_url, profile.model, chosen(state, profile.base_url, profile.model))   # keeps /window
            getattr(tui.agent, '__dict__', {}).pop('_window_limits', None)
            return 'Выученный предел окна сброшен'
        except (OSError, ValueError, AttributeError):
            return 'Предел окна не сброшен: файл не записался'
    if fix_id == 'git_init':
        project = Path(tui.project)
        found = [name for name in _SECRETS if (project / name).exists()]
        if found:
            ignored = _git(project, 'check-ignore', *found)
            listed = set((ignored.stdout if ignored is not None else '').split())
            risky = [name for name in found if name not in listed]
            if risky:
                return 'Коммит не сделан: в проекте есть %s и они не в .gitignore. Добавьте их в .gitignore и повторите /doctor+.' % ', '.join(risky)
        inside = _git(project, 'rev-parse', '--show-toplevel')
        if inside is None or inside.returncode != 0:
            done = _git(project, 'init', '-q')
            if done is None or done.returncode != 0:
                return 'git init не удался: ' + ((done.stderr if done else '') or '').strip()[:200]
        _git(project, 'add', '-A', timeout=60)
        done = _git(project, '-c', 'user.name=unicore', '-c', 'user.email=unicore@localhost', 'commit', '-q', '-m',
                    'Начальное состояние', timeout=60)
        if done is None or done.returncode != 0:
            return 'Коммит не сделан: ' + ((done.stderr or done.stdout) if done else 'git недоступен').strip()[:200]
        return 'Репозиторий готов: первый коммит «Начальное состояние»'
    if fix_id == 'python_checker':
        from .diagnostics import install_python_checker
        ok, message = install_python_checker()
        return ('Проверка Python: ' + message + ' · заработает со следующей правки') if ok else 'Проверка Python: ' + message
    if fix_id == 'ts_checker':
        from .diagnostics import install_ts_checker
        ok, message = install_ts_checker()
        return ('Проверка JS/TS: ' + message + ' · заработает со следующей правки') if ok else 'Проверка JS/TS: ' + message
    if fix_id == 'recover':
        tui._dispatch(tui.open_recovery)
        return 'Открываю разбор журнала'
    return 'Неизвестное исправление'


# ------------------------------------------------------------------------------------------------ interface

def open_doctor(tui, fix=False):
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import CheckboxList
    from .tui import button, dialog
    from .changes_view import _Scroller
    if tui.picker is not None:
        tui.notice('Сначала закройте открытое окно.')
        return False
    if tui.state.busy:
        tui.notice('/doctor доступен после завершения текущей задачи.')
        return False
    try:
        blocked = tui._recovery_blocked_now() if tui.agent is not None else False   # the journal: on this thread
    except Exception:  # noqa: BLE001
        blocked = True
    tui._toast('Проверяю: модель, связь, git, диск, память…', 6)
    width = max(60, tui.app.output.get_size().columns - 10)

    def work():
        checks = run_checks(tui, blocked)
        saved = save_report(_state_dir(tui), checks)
        tui._dispatch(lambda: show(checks, saved))

    def show(checks, saved):
        if tui.picker is not None or tui.state.busy:
            tui.notice('\n'.join(line for _, line in report_lines(checks)))
            return
        lines = report_lines(checks)
        if saved is not None:
            lines += [('', ''), ('class:hint', 'Отчёт сохранён: %s (ключей в нём нет)' % saved)]
        fixes = available_fixes(tui, checks) if fix else []
        if fix and not fixes:
            lines += [('', ''), ('class:hint', 'Исправлять автоматически нечего.')]
        elif not fix and available_fixes(tui, checks):
            lines += [('', ''), ('class:hint', 'Часть пунктов можно исправить: /doctor+')]
        lines = _wrapped(lines, width - 6)       # long details wrap instead of being cut at the right edge
        report = _Scroller(lines, selectable=False, on_escape=tui.close_theme_picker)
        close = button('Закрыть', handler=tui.close_theme_picker)
        if not fixes:
            panel = dialog(title='Диагностика Unicore', body=report.window, buttons=[close], with_background=True,
                           preferred_width=width)
            tui.picker = panel
            tui._picker_floats = panel      # over the conversation, like the model menu
            tui.app.layout.focus(report.window)
            tui.app.invalidate()
            return
        report.window.height = min(len(lines) + 1, 18)
        choices = CheckboxList(values=[(item.id, '%s — %s' % (item.title, item.effect)) for item in fixes],
                               default_values=[item.id for item in fixes if item.safe])

        def apply():
            selected = list(choices.current_values)
            tui.close_theme_picker()
            if not selected:
                tui.notice('Ничего не выбрано: ничего не изменено.')
                return
            if 'python_checker' in selected or 'ts_checker' in selected:
                tui._toast('Ставлю проверку кода: до 2–4 минут, можно работать дальше', 6)

            def run():                               # off the interface: an install takes minutes
                results = []
                for item in fixes:
                    if item.id in selected:
                        try:
                            results.append('• ' + item.title + ': ' + apply_fix(tui, item.id))
                        except Exception as exc:  # noqa: BLE001
                            results.append('• ' + item.title + ': не удалось (' + type(exc).__name__ + ')')
                tui.notice('Исправления /doctor+:\n' + '\n'.join(results))
            threading.Thread(target=run, name='unicore-doctor-fix', daemon=True).start()
        hint = Window(FormattedTextControl([('class:hint', 'Отметьте, что исправить (Пробел), затем «Применить отмеченные». '
                                                        'Без вашего выбора ничего не меняется.')]), height=2, wrap_lines=True)
        go = button('Применить отмеченные', handler=apply)
        panel = dialog(title='Диагностика и исправления', body=HSplit([report.window, hint, choices]), buttons=[close, go],
                       with_background=True, preferred_width=width)
        tui.picker = panel
        tui._picker_floats = panel      # over the conversation, like the model menu
        tui.app.layout.focus(choices)
        tui.app.invalidate()

    threading.Thread(target=work, name='unicore-doctor', daemon=True).start()
    return True
