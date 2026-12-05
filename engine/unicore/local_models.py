"""«/local»: a model that runs on this computer — found, started when needed, and connected.

Three programs are known, all with an OpenAI-compatible API on this computer only:
Ollama (port 11434), LM Studio (1234) and llama.cpp's llama-server (8080). /local looks for one that is already
running; when none is, it starts Ollama or LM Studio if they are installed; then it lists the models and opens
/models on them. Nothing is installed by this command: when no program is found it says how to install one.

Ollama gives a model 4096 tokens of context unless told otherwise — less than one request of an agent. So for
every installed Ollama model a twin with a larger window is created («gpt-oss:20b-ctx32k»: the same weights, a
few kilobytes of settings), and the twins are what /local offers. The window follows the graphics memory of
the computer, or is given: /local 32k.

/local pull <model> downloads a model through Ollama (gigabytes: only on this explicit command), /local stop
stops the server this command started (never one that was already running), /local status shows what is found.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from .model_catalog import LOCAL_TITLE

RUNNERS = (
    {'key': 'ollama', 'title': 'Ollama', 'port': 11434, 'program': 'ollama', 'start': ('serve',)},
    {'key': 'lmstudio', 'title': 'LM Studio', 'port': 1234, 'program': 'lms', 'start': ('server', 'start')},
    {'key': 'llamacpp', 'title': 'llama.cpp', 'port': 8080, 'program': 'llama-server', 'start': None},   # needs a model file
)
MIN_WINDOW = 16384        # below this one request of the agent (instructions + tools) leaves no room to work
VARIANT = re.compile(r'-?ctx(\d+)k$')
# Models for a coding agent that call tools, by the memory they need (checked 11.2026; names: ollama.com/library).
SUGGESTED = ((8, 'granite4.2:8b', '5 ГБ'), (16, 'gemma4:12b', '8 ГБ'), (16, 'gpt-oss:20b', '14 ГБ'), (24, 'qwen3.8:27b', '18 ГБ'))


def _open(url, data=None, timeout=3.0, method=None):
    body = json.dumps(data).encode('utf-8') if data is not None else None
    request = Request(url, data=body, method=method or ('POST' if body is not None else 'GET'),
                      headers={'Accept': 'application/json', 'Content-Type': 'application/json', 'User-Agent': 'unicore'})
    return build_opener(ProxyHandler({})).open(request, timeout=timeout)      # this computer only: never a proxy


def _json(url, data=None, timeout=3.0):
    try:
        with _open(url, data, timeout) as response:
            return json.loads(response.read(4 * 1024 * 1024).decode('utf-8'))
    except (HTTPError, URLError, OSError, ValueError):
        return None


def base(runner):
    """http://127.0.0.1:<port> of a runner; OLLAMA_HOST (the program's own setting) moves Ollama's."""
    if runner['key'] == 'ollama':
        host = os.environ.get('OLLAMA_HOST', '').strip()
        match = re.fullmatch(r'(?:https?://)?(127\.0\.0\.1|localhost|0\.0\.0\.0)?:?(\d{2,5})?/?', host) if host else None
        if match and match.group(2):
            return 'http://127.0.0.1:' + match.group(2)
    return 'http://127.0.0.1:' + str(runner['port'])


def served(runner):
    """Model ids the runner serves right now, or None when nothing answers on its port."""
    value = _json(base(runner) + '/v1/models', timeout=1.5)
    data = value.get('data') if isinstance(value, dict) else None
    if not isinstance(data, list):
        return None
    return [item['id'] for item in data if isinstance(item, dict) and isinstance(item.get('id'), str)]


def program(runner):
    """The runner's program on this computer, or None: PATH first, then where its installer puts it."""
    name = runner['program']
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    local = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData' / 'Local')
    places = {'ollama': (local / 'Programs' / 'Ollama' / 'ollama.exe', Path('/usr/local/bin/ollama'), Path('/opt/homebrew/bin/ollama'),
                         Path('/Applications/Ollama.app/Contents/Resources/ollama')),
              'lms': (home / '.lmstudio' / 'bin' / 'lms.exe', home / '.lmstudio' / 'bin' / 'lms',
                      home / '.cache' / 'lm-studio' / 'bin' / 'lms.exe', home / '.cache' / 'lm-studio' / 'bin' / 'lms')}
    for place in places.get(name, ()):
        if place.is_file():
            return str(place)
    return None


# ------------------------------------------------------------------------------------------------ the computer

def memory_gb():
    """Installed memory in GB, or None."""
    try:
        if os.name == 'nt':
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong)] + \
                           [(name, ctypes.c_ulonglong) for name in ('total', 'free', 'page_total', 'page_free',
                                                                    'virtual_total', 'virtual_free', 'extended')]
            status = Status()
            status.length = ctypes.sizeof(Status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.total / 1024 ** 3)
            return None
        if sys.platform == 'darwin':
            done = subprocess.run(['sysctl', '-n', 'hw.memsize'], capture_output=True, text=True, timeout=3)
            return round(int(done.stdout.strip()) / 1024 ** 3)
        with open('/proc/meminfo', encoding='ascii') as handle:
            for line in handle:
                if line.startswith('MemTotal:'):
                    return round(int(line.split()[1]) / 1024 ** 2)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass
    return None


def graphics_gb():
    """Memory of the largest NVIDIA card in GB (nvidia-smi), or None: no such card, or another vendor."""
    tool = shutil.which('nvidia-smi')
    if not tool:
        return None
    try:
        done = subprocess.run([tool, '--query-gpu=memory.total', '--format=csv,noheader,nounits'], capture_output=True,
                              text=True, timeout=5, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        sizes = [int(line.strip()) for line in done.stdout.splitlines() if line.strip().isdigit()]
        return round(max(sizes) / 1024) if sizes else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def window_for(graphics, memory):
    """A context window the computer can hold next to the model (tokens)."""
    if sys.platform == 'darwin' and memory:            # Apple: one memory for both
        graphics = graphics or memory * 2 // 3
    if graphics and graphics >= 24:
        return 65536
    if graphics and graphics >= 12:
        return 32768
    return MIN_WINDOW


def parse_window(text):
    """'32k' / '32768' -> tokens, or None."""
    from .context_limits import parse_window as shared
    return shared(text)


def suggestions(graphics, memory):
    """Models worth downloading for this computer: [(tag, size)], the largest that fits first."""
    budget = graphics or ((memory or 16) * 2 // 3 if sys.platform == 'darwin' else (memory or 16) // 2)
    fit = [(tag, size) for need, tag, size in SUGGESTED if need <= max(budget, 8)]
    return list(reversed(fit))[:2]


# ------------------------------------------------------------------------------------------------ Ollama

def ollama_installed(url):
    """[(name, bytes)] of the models Ollama has on disk, or None when it does not answer."""
    value = _json(url + '/api/tags')
    models = value.get('models') if isinstance(value, dict) else None
    if not isinstance(models, list):
        return None
    return [(item['name'], int(item.get('size') or 0)) for item in models if isinstance(item, dict) and isinstance(item.get('name'), str)]


POWER = {'normal': 'Обычная', 'max': 'Максимум'}


def power():
    """The power setting for the models of this computer: 'normal' (the computer stays usable) or 'max' (everything
    for the model)."""
    try:
        from . import runtime_settings
        value = runtime_settings.get('local_power')
    except Exception:  # noqa: BLE001
        value = None
    return value if value in POWER else 'normal'


def power_environment(level):
    """Ollama's own settings for a server started here. «Максимум»: flash attention (less memory for the window, so
    more of the model fits the graphics card), the model stays loaded, all memory goes to one conversation."""
    if level != 'max':
        return {}
    return {'OLLAMA_FLASH_ATTENTION': '1', 'OLLAMA_KEEP_ALIVE': '-1', 'OLLAMA_NUM_PARALLEL': '1',
            'OLLAMA_MAX_LOADED_MODELS': '1', 'OLLAMA_GPU_OVERHEAD': '0'}


def power_parameters(level, logical=None):
    """Model parameters of a twin. «Максимум»: every physical core and a bigger batch (the prompt is read faster).
    The layers on the graphics card stay Ollama's choice: it puts there as many as fit — forcing more would fail."""
    if level != 'max':
        return {}
    logical = logical or os.cpu_count() or 4
    return {'num_thread': max(1, logical // 2), 'num_batch': 1024}


def twins_of(name, names):
    """The «…ctxNk» twins of `name` among `names` (same weights, another window)."""
    pattern = re.compile(re.escape(name) + (r'-ctx\d+k$' if ':' in name else r':ctx\d+k$'))
    return [other for other in names if other != name and pattern.match(other)]


def base_of(name):
    """'qwen:9b-ctx32k' -> 'qwen:9b'; a name without a twin suffix stays."""
    return re.sub(r'(?:-|:)ctx\d+k$', '', name) or name


def remove_model(url, name, timeout=60.0):
    """Delete an Ollama model from disk with its «…ctxNk» twins (they share the weights: the space comes back only
    when all are gone). Returns (removed names, freed bytes, problem)."""
    installed = ollama_installed(url)
    if installed is None:
        return [], 0, 'Ollama не отвечает на ' + url + ' — запустите её и повторите'
    sizes = dict(installed)
    if name not in sizes:
        return [], 0, 'в Ollama нет модели «%s»' % name
    targets = twins_of(name, sizes) + [name]
    removed = []
    for target in targets:
        try:
            with _open(url + '/api/delete', {'model': target, 'name': target}, timeout, method='DELETE'):
                pass
        except HTTPError as exc:
            if exc.code != 404:
                return removed, 0, 'Ollama не удалила «%s» (HTTP %d)' % (target, exc.code)
        except (URLError, OSError) as exc:
            return removed, 0, 'Ollama не удалила «%s» (%s)' % (target, type(exc).__name__)
        removed.append(target)
    left = {other for other, _ in (ollama_installed(url) or ())}
    shared = [other for other in left if base_of(other) == base_of(name)]
    return removed, 0 if shared else sizes.get(name, 0), ''


def ollama_store():
    """Where Ollama keeps its models on this computer (OLLAMA_MODELS moves it)."""
    moved = os.environ.get('OLLAMA_MODELS', '').strip()
    return Path(moved) if moved else Path.home() / '.ollama' / 'models'


def remove(tui, name, current='', after=None):
    """Ask, then delete an Ollama model (and its twins) from this computer; `after()` runs once it is over."""
    url = base(RUNNERS[0])
    if not name:
        tui.notice('Что удалить: /local rm <модель>. Список: /models → «На этом компьютере» (там же Delete на строке модели).')
        return True
    installed = ollama_installed(url)
    if installed is None:
        tui.notice('Ollama не отвечает на %s — запустите её, тогда удалю. Сами файлы лежат в %s.' % (url, ollama_store()))
        return True
    installed = dict(installed)
    if name not in installed:
        tui.notice('В Ollama нет модели «%s». Удалять отсюда можно модели Ollama; LM Studio удаляет свои в разделе «Мои модели».' % name)
        return True
    twins = twins_of(name, installed)
    if current and current in [name] + twins:
        tui.notice('«%s» сейчас отвечает в этой сессии — сначала переключитесь на другую модель (/models).' % current)
        return True

    def run(answer):
        if answer != 'yes':
            if callable(after):
                after()
            return

        def work():
            removed, freed, problem = remove_model(url, name)
            parts = []
            if removed:
                parts.append('Удалено из Ollama: ' + ', '.join('«%s»' % item for item in removed) + '.')
                parts.append(('Освобождено ~%s.' % gb(freed)) if freed else
                             'Веса остались: их ещё использует другая модель с тем же файлом.')
            if problem:
                parts.append(problem + '.')
            tui.notice(' '.join(parts))
            if callable(after):
                tui._dispatch(after)
        threading.Thread(target=work, name='unicore-local-rm', daemon=True).start()
    note = ('Модель «%s» будет удалена с диска%s. Ollama хранит её в %s. Вернуть можно только скачав заново.'
            % (name, (' вместе с двойниками ' + ', '.join(twins)) if twins else '', ollama_store()))
    return _choose(tui, 'Удалить модель с этого компьютера?', note,
                   [('no', 'Нет, оставить'), ('yes', 'Удалить' + (' (%s)' % gb(installed[name]) if installed.get(name) else ''))],
                   'Выбрать', run, default='no')


def variant_name(name, window):
    """'gpt-oss:20b' -> 'gpt-oss:20b-ctx32k'; 'model' -> 'model:ctx32k'."""
    suffix = 'ctx' + str(window // 1024) + 'k'
    return name + '-' + suffix if ':' in name else name + ':' + suffix


def is_variant(name):
    return bool(VARIANT.search(name))


def twin_power(url, twin):
    """'max' when the twin was made with «Максимум» parameters, else 'normal'."""
    card = _json(url + '/api/show', {'model': twin, 'name': twin}, timeout=5.0)
    return 'max' if isinstance(card, dict) and 'num_batch' in str(card.get('parameters') or '') else 'normal'


def ensure_variants(url, window, installed=None, level=None):
    """A twin with `window` tokens of context for each installed chat model, made for the power `level` (a twin of
    the other power is made again: it costs nothing, the weights are shared). Returns ([twin names], [problems])."""
    installed = ollama_installed(url) if installed is None else installed
    level = level or power()
    names = [name for name, _ in installed or ()]
    twins, problems = [], []
    for name in names:
        if is_variant(name) or 'embed' in name.lower():
            continue
        twin = variant_name(name, window)
        if twin not in names or twin_power(url, twin) != level:
            done = _json(url + '/api/create', {'model': twin, 'from': name, 'stream': False,
                                               'parameters': {'num_ctx': window, **power_parameters(level)}},
                         timeout=60.0)
            if not isinstance(done, dict) or done.get('status') != 'success':
                problems.append(name)
                continue
        twins.append(twin)
        if len(twins) >= 12:
            break
    return twins, problems


def pull(url, model, progress, cancel=None):
    """Download a model through Ollama. `progress(done_bytes, total_bytes, status)`. Returns '' or what went wrong."""
    try:
        with _open(url + '/api/pull', {'model': model, 'stream': True}, timeout=60.0) as response:
            for raw in response:
                if cancel is not None and cancel.is_set():
                    return 'остановлено'
                try:
                    item = json.loads(raw.decode('utf-8'))
                except ValueError:
                    continue
                if item.get('error'):
                    return str(item['error'])[:200]
                progress(int(item.get('completed') or 0), int(item.get('total') or 0), str(item.get('status') or ''))
                if item.get('status') == 'success':
                    return ''
    except HTTPError as exc:
        return 'Ollama ответила ошибкой HTTP ' + str(exc.code)
    except (URLError, OSError) as exc:
        return 'связь с Ollama прервалась (' + type(exc).__name__ + ')'
    return ''


# ------------------------------------------------------------------------------------------------ start and stop

def _record(state):
    return Path(state) / 'local' / 'started.json' if state is not None else None


def start(runner, state, window=None, wait=25.0):
    """Start the runner's server apart from this program (it keeps running after [unicore] is closed).
    Returns '' when it answers, or what went wrong."""
    binary = program(runner)
    if binary is None or runner['start'] is None:
        return 'программа не найдена'
    environment = dict(os.environ)
    level = power()
    if runner['key'] == 'ollama' and window:
        environment['OLLAMA_CONTEXT_LENGTH'] = str(window)
    if runner['key'] == 'ollama':
        environment.update(power_environment(level))
    log = None
    try:
        if state is not None:
            folder = Path(state) / 'local'
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            log = open(folder / (runner['key'] + '.log'), 'ab')
        options = {'stdin': subprocess.DEVNULL, 'stdout': log or subprocess.DEVNULL, 'stderr': log or subprocess.DEVNULL,
                   'env': environment, 'close_fds': True}
        if os.name == 'nt':
            options['creationflags'] = (getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'DETACHED_PROCESS', 0)
                                        | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                                        | (getattr(subprocess, 'HIGH_PRIORITY_CLASS', 0) if level == 'max' else 0))
        else:
            options['start_new_session'] = True
        process = subprocess.Popen([binary, *runner['start']], **options)
    except (OSError, ValueError) as exc:
        return 'не запустилась (' + type(exc).__name__ + ')'
    finally:
        if log is not None:
            log.close()
    record = _record(state)
    if record is not None and runner['key'] == 'ollama':     # `lms server start` returns at once: nothing of ours to stop
        try:
            record.write_text(json.dumps({'runner': runner['key'], 'pid': process.pid, 'at': time.time()}), encoding='utf-8')
        except OSError:
            pass
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if served(runner) is not None:
            return ''
        if runner['key'] == 'ollama' and process.poll() is not None:
            return 'завершилась сразу (код %s); журнал: %s' % (process.returncode, Path(state) / 'local' / 'ollama.log' if state else 'нет')
        time.sleep(0.4)
    return 'не ответила за %d с' % int(wait)


def stop(state):
    """Stop the server /local started in this state folder. Returns a line for the person."""
    record = _record(state)
    try:
        data = json.loads(record.read_text(encoding='utf-8'))
        pid = int(data['pid'])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 'Эта команда не запускала локальный сервер: останавливать нечего. Ollama из трея закрывается там же.'
    runner = next((item for item in RUNNERS if item['key'] == data.get('runner')), RUNNERS[0])
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        else:
            import signal
            os.kill(pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        record.unlink()
    except OSError:
        pass
    for _ in range(20):
        if served(runner) is None:
            return runner['title'] + ' остановлена.'
        time.sleep(0.25)
    return runner['title'] + ' всё ещё отвечает: похоже, она была запущена не этой командой.'


# ------------------------------------------------------------------------------------------------ the whole step

def find(runners=RUNNERS):
    """(runner, model ids) of the first runner that answers, else (None, None)."""
    for runner in runners:
        models = served(runner)
        if models is not None:
            return runner, models
    return None, None


def install_help():
    if os.name == 'nt':
        return ('Установите Ollama: в PowerShell выполните  winget install Ollama.Ollama  (или скачайте установщик с '
                'ollama.com/download), затем снова /local.')
    if sys.platform == 'darwin':
        return 'Установите Ollama: brew install ollama (или приложение с ollama.com/download), затем снова /local.'
    return 'Установите Ollama по инструкции на ollama.com/download, затем снова /local.'


def prepare(state, window=None, runners=RUNNERS, say=lambda text: None):
    """Find or start a local server and get its models ready.
    Returns {'ok', 'lines', and when ok: 'title', 'url', 'models', 'windows'}."""
    from .local_fit import hardware, hardware_line
    hw = hardware(fresh=True)
    graphics, memory = hw['vram'], hw['memory']
    chosen = window or window_for(graphics, memory)
    lines = [hardware_line(hw)]
    runner, models = find(runners)
    started = False
    if runner is None:
        for candidate in runners:
            if candidate['start'] is not None and program(candidate):
                say('Запускаю ' + candidate['title'] + '…')
                problem = start(candidate, state, chosen)
                if problem:
                    return {'ok': False, 'lines': lines + [candidate['title'] + ' ' + problem + '.']}
                runner, models, started = candidate, served(candidate) or [], True
                break
    if runner is None:
        return {'ok': False, 'lines': lines + ['Программа для локальных моделей не найдена (искал Ollama, LM Studio, llama-server).',
                                               install_help()]}
    url = base(runner)
    level = power()
    lines.append(runner['title'] + (': запущена этой командой (остановить — /local stop)' if started else ': уже работала') + ' · ' + url)
    lines.append('Мощность: ' + POWER[level] + (' — все ядра, большой пакет, модель не выгружается' if level == 'max' else
                                                 ' — компьютер остаётся отзывчивым') + ' · сменить: /local power max|normal')
    if level == 'max' and runner['key'] == 'ollama' and not started and power_environment(level):
        lines.append('Ollama запущена не мной, её собственные настройки (flash attention, держать модель в памяти) не поменять '
                     'отсюда: закройте Ollama (значок в трее или строке меню) и повторите /local — запущу её на максимум.')
    windows = {}
    if runner['key'] == 'ollama':
        installed = ollama_installed(url) or []
        plain = [name for name, _ in installed if not is_variant(name) and 'embed' not in name.lower()]
        if not plain:
            picks = suggestions(graphics, memory)
            lines.append('Моделей в Ollama пока нет. Скачать (это гигабайты, один раз):')
            lines += ['  /local pull %s   — %s' % (tag, size) for tag, size in picks]
            lines.append('Другие модели: ollama.com/library (нужны с пометкой tools) · по ссылке: /local pull https://huggingface.co/… '
                         '· свой файл .gguf: /local file. Без видеокарты модель работает, но медленно.')
            return {'ok': False, 'lines': lines}
        say('Готовлю модели: окно %dk…' % (chosen // 1024))
        twins, problems = ensure_variants(url, chosen, installed)
        if twins:
            models = twins
            windows = {name: chosen for name in twins}
            lines.append('Окно контекста %dk: для каждой модели создан двойник «…ctx%dk» (те же веса, место не занимает).'
                         % (chosen // 1024, chosen // 1024))
        if problems or not twins:
            models = (twins or []) + [name for name in plain if name in (problems or plain)]
            lines.append('Двойник не создан для: ' + ', '.join(problems or plain) + '. У таких моделей окно Ollama по умолчанию — '
                         '4096, агенту этого мало: обновите Ollama или закройте её в трее и повторите /local (запущу с нужным окном).')
    else:
        models = [name for name in models or [] if 'embed' not in name.lower()]
        if not models:
            return {'ok': False, 'lines': lines + ['Сервер работает, но модель в нём не загружена: загрузите модель в '
                                                   + runner['title'] + ' и повторите /local.']}
        if runner['key'] == 'lmstudio' and program(runner):
            said = lmstudio_load(models[0], chosen, level)
            if said:
                lines.append(said)
        lines.append('Проверьте в ' + runner['title'] + ' длину контекста модели: агенту нужно от %dk (по умолчанию там часто 4096).'
                     % (MIN_WINDOW // 1024))
    return {'ok': True, 'lines': lines, 'title': LOCAL_TITLE + runner['title'], 'url': url + '/v1', 'models': models,
            'windows': windows, 'runner': runner['key']}


def lmstudio_load(model, window, level, timeout=180.0):
    """LM Studio: load the model with the window and, for «Максимум», every layer it can on the graphics card
    (`lms load … --gpu max`). Returns a line for the person, or '' when there is nothing to say."""
    binary = program(RUNNERS[1])
    if binary is None:
        return ''
    command = [binary, 'load', model, '--context-length', str(window), '-y']
    if level == 'max':
        command[3:3] = ['--gpu', 'max']
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              encoding='utf-8', errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return 'LM Studio: модель не загрузил командой lms — загрузите её в самой программе.'
    if done.returncode != 0:
        said = [line.strip() for line in (done.stderr or done.stdout or '').splitlines() if line.strip()]
        return 'LM Studio не загрузила модель: ' + (said[-1][:160] if said else 'код %d' % done.returncode)
    return 'LM Studio: «%s» загружена, окно %dk%s.' % (model, window // 1024, ', всё на видеокарту, что влезет' if level == 'max' else '')


def set_power(tui, level):
    """/local power max|normal: one setting for Ollama, LM Studio and your own llama.cpp server."""
    from . import runtime_settings
    if level not in POWER:
        tui.notice('Мощность локальных моделей сейчас: %s. /local power max — всё для модели: все ядра, большой пакет, '
                   'модель не выгружается, высокий приоритет; /local power normal — компьютер остаётся отзывчивым.' % POWER[power()])
        return True
    runtime_settings.set_value('local_power', level)
    try:                                              # your own llama-server follows the same setting
        from . import llama_server as L
        from .llama_ui import _state, set_mode
        if L.configured(L.load(_state(tui))):
            set_mode(tui, level)
    except Exception:  # noqa: BLE001
        pass
    tui.notice('Мощность локальных моделей: %s. Ollama и LM Studio применят её при следующем /local (двойники «…ctx» '
               'пересоздадутся, это мгновенно); свой сервер llama.cpp перезапускается сам.' % POWER[level])
    return True


def status_lines(state, runners=RUNNERS):
    lines = []
    for runner in runners:
        models = served(runner)
        binary = program(runner)
        if models is not None:
            lines.append('%s: работает на %s · моделей: %d' % (runner['title'], base(runner), len(models)))
        elif binary:
            lines.append('%s: установлена (%s), не запущена' % (runner['title'], binary))
        else:
            lines.append('%s: не найдена' % runner['title'])
    from .local_fit import hardware, hardware_line
    hw = hardware()
    lines.append(hardware_line(hw) + ' · окно по умолчанию: %dk · что подойдёт: /local fit' % (window_for(hw['vram'], hw['memory']) // 1024))
    return lines


# ------------------------------------------------------------------------------------------------ the command

HELP = ('/local — плитки: модели этого компьютера и что с ними сделать · /local find — найти или запустить и выбрать · /local 32k — то же с окном 32k\n'
        '/local pull <модель> — скачать из библиотеки Ollama · /local pull <ссылка Hugging Face> — файлы репозитория на выбор\n'
        '/local file — подключить файл .gguf: выбрать файл и окно контекста · /local file <путь> [окно, например 64k]\n'
        '/local fit — что подойдёт этому компьютеру: файлы, модели в Ollama и что скачать, с окном для каждой\n'
        '/local rm <модель> — удалить модель Ollama с диска (вместе с её двойниками …ctxNk)\n'
        '/local power max|normal — мощность для всех локальных моделей: «Максимум» отдаёт модели весь компьютер\n'
        '/local stop — остановить скачивание или сервер, запущенный этой командой · /local status')


def open_local(tui, argument=''):
    """/local in the full-screen interface."""
    from .doctor import _state_dir
    words = (argument or '').split()
    state = _state_dir(tui)
    if words[:1] == ['server']:                  # your own llama-server, kept by [unicore] (llama_ui.py)
        from .llama_ui import command
        return command(tui, words[1:])
    if words[:1] == ['status']:
        tui.notice('Локальные модели:\n' + '\n'.join('  ' + line for line in status_lines(state)) + '\n' + HELP)
        return True
    if words[:1] == ['stop']:
        cancel = tui.__dict__.get('_local_pull_cancel')
        if cancel is not None:
            cancel.set()
            tui.notice('Скачивание останавливаю.')
            return True
        threading.Thread(target=lambda: tui.notice(stop(state)), name='unicore-local', daemon=True).start()
        return True
    if words[:1] == ['pull']:
        link = hf_reference(words[1]) if len(words) == 2 else None
        if link is not None:
            return pull_from_hf(tui, state, link[0], link[1])
        if len(words) != 2 or not re.fullmatch(r'[A-Za-z0-9._/-]+(?::[A-Za-z0-9._-]+)?', words[1]):
            tui.notice('Что скачать: /local pull <модель или ссылка>. Примеры: /local pull gpt-oss:20b (названия: ollama.com/library) '
                       'или /local pull https://huggingface.co/автор/модель-GGUF — покажу файлы на выбор.')
            return True
        return _pull(tui, state, words[1])
    if words[:1] == ['power']:
        return set_power(tui, words[1] if len(words) > 1 else '')
    if words[:1] in (['rm'], ['remove'], ['delete']):
        try:
            current = tui._models_current().model
        except Exception:  # noqa: BLE001
            current = ''
        return remove(tui, words[1] if len(words) > 1 else '', current)
    if words[:1] == ['fit']:
        tui._toast('Смотрю компьютер и модели…', 4)

        def report():
            from .local_fit import hardware
            hw = hardware(fresh=True)
            tui.notice('\n'.join(fit_lines(hw, fit_rows(hw, tui.project))))
        threading.Thread(target=report, name='unicore-local-fit', daemon=True).start()
        return True
    if words[:1] == ['file']:
        rest = (argument or '').split(None, 1)[1] if len(words) > 1 else ''
        size = parse_window(rest.rsplit(None, 1)[-1]) if rest and not rest.lower().rstrip('"\'').endswith('.gguf') else None
        if size is not None:
            rest = rest.rsplit(None, 1)[0] if ' ' in rest else ''
        return open_file(tui, state, rest, size)
    if not words:
        return open_launcher(tui, state)
    if words[:1] in (['find'], ['найти']):
        words = words[1:]
    window = parse_window(words[0]) if words else None
    if words and window is None:
        tui.notice(HELP)
        return True
    return _connect(tui, state, window)


def _connect(tui, state, window=None, prefer=None):
    """Find or start a local server, get its models ready, open /models on them (on `prefer` when it is there)."""
    if window is not None and window < MIN_WINDOW:
        tui.notice('Окно меньше %dk агенту не подходит: один его запрос занимает около 6k.' % (MIN_WINDOW // 1024))
        return True
    if tui.state.busy:
        tui.notice('/local доступна после завершения текущей задачи.')
        return True
    if tui.__dict__.get('_local_running'):
        tui._toast('Уже ищу локальную модель…', 3)
        return True
    tui._local_running = True
    tui._toast('Ищу модель на этом компьютере…', 4)

    def work():
        result, server, error = {'ok': False, 'lines': ['Поиск не удался.']}, None, ''
        try:
            result = prepare(state, window, say=lambda text: tui._toast(text, 6))
            if result['ok']:
                from .model_catalog import CatalogError, ModelList, add_server, save_cache
                try:
                    server = add_server(result['title'], result['url'], False)
                    models = ModelList(result['models'])
                    models.windows = dict(result['windows'])
                    save_cache(tui._models_state_dir(), 'custom:' + server.slug, server.base_url, models)
                except (CatalogError, OSError, ValueError) as exc:
                    error = str(exc) or type(exc).__name__
        except Exception as exc:  # noqa: BLE001 - the command reports, never crashes the interface
            result = {'ok': False, 'lines': ['Поиск не удался: ' + type(exc).__name__]}
        finally:
            tui._local_running = False

        def done():
            text = 'Локальная модель:\n' + '\n'.join('  ' + line for line in result['lines'])
            if not result['ok'] or server is None:
                tui.notice(text + ('\n  Не удалось записать сервер: ' + error if error else ''))
                return
            tui.notice(text + '\n  Выберите модель в открывшемся списке (Enter) — разговор продолжится на ней.')
            if tui.picker is None and tui.pending is None:
                tui.open_model_picker(query='', notice=result['title'] + ': моделей ' + str(len(result['models'])) + '. Enter — выбрать.')
                ours = [row for row in tui.models_rows if row.provider == 'custom:' + server.slug and row.kind == 'model']
                first = next((row for row in ours if prefer and (row.text == prefer or row.text.startswith(prefer + '-ctx'))), None) \
                    or (ours[0] if ours else None)
                if first is not None:
                    tui._models_select(first)
        tui._dispatch(done)
    threading.Thread(target=work, name='unicore-local', daemon=True).start()
    return True


def _pull(tui, state, model):
    if tui.__dict__.get('_local_pull_cancel') is not None:
        tui.notice('Одна модель уже скачивается. Остановить: /local stop.')
        return True
    from . import download_ui
    cancel = tui._local_pull_cancel = threading.Event()
    report = download_ui.begin(tui, model)        # «Загрузка модели» tracking; the dialog reads this record
    only_toast = getattr(tui, 'app', None) is None     # /local in a non-fullscreen session: fall back to toasts
    if not only_toast:
        tui._dispatch(lambda: download_ui.open_dialog(tui))
    else:
        tui._toast('Скачивание ' + model + ': подключаюсь к Ollama…', 5)

    def work():
        problem = ''
        try:
            runner = RUNNERS[0]
            if served(runner) is None:
                if not program(runner):
                    problem = 'Ollama не найдена. ' + install_help(); return
                started = start(runner, state)
                if started:
                    problem = 'Ollama ' + started + '.'; return
            shown = [0.0]

            def progress(done, total, status):
                report(done, total, status)       # live bar/%, speed and ETA in the «Загрузка модели» dialog
                now = time.monotonic()
                if only_toast and total and now - shown[0] >= 2.0:
                    shown[0] = now
                    tui._toast('Скачиваю %s: %.1f из %.1f ГБ (%d%%) · остановить: /local stop'
                               % (model, done / 1024 ** 3, total / 1024 ** 3, done * 100 // total), 4)
            problem = pull(base(runner), model, progress, cancel)
            if problem and cancel.is_set():
                problem = 'остановлено'
            if problem:
                problem = problem + ('' if model.startswith('hf.co/') else ' Название проверьте на ollama.com/library.')
        finally:
            tui._local_pull_cancel = None
            download_ui.finish(tui, problem)       # dialog buttons swap, or a one-line result when свёрнуто/plain
    threading.Thread(target=work, name='unicore-local-pull', daemon=True).start()
    return True


# ------------------------------------------------------------------------------------------------ Hugging Face and files

HF_LINK = re.compile(r'^(?:https?://)?(?:www\.)?(?:huggingface\.co|hf\.co)/([A-Za-z0-9][\w.-]*/[\w.-]+)'
                     r'(?:/(?:blob|resolve|tree)/[^/]+(?:/(.+?))?)?/?(?:\?.*)?$')
HF_SHORT = re.compile(r'^(?:hf\.co|huggingface\.co)/([A-Za-z0-9][\w.-]*/[\w.-]+):([\w.-]+)$')
SPLIT_PART = re.compile(r'-\d{5}-of-\d{5}\.gguf$', re.I)


def hf_reference(text):
    """A Hugging Face link or «hf.co/user/repo:tag» -> (repository, file or quantization or None); else None."""
    text = (text or '').strip()
    short = HF_SHORT.match(text)
    if short:
        return short.group(1), short.group(2)
    match = HF_LINK.match(text)
    if not match:
        return None
    path = match.group(2) or ''
    name = path.rsplit('/', 1)[-1] if path.lower().endswith('.gguf') else None
    return match.group(1), name


def hf_files(repository, timeout=15.0):
    """([(file name, bytes)] of the repository's GGUF files, smallest first; '') or ([], what went wrong).
    Open repositories only: no token is sent."""
    url = 'https://huggingface.co/api/models/' + repository + '/tree/main?recursive=true'
    try:
        with build_opener().open(Request(url, headers={'Accept': 'application/json', 'User-Agent': 'unicore'}), timeout=timeout) as response:
            value = json.loads(response.read(8 * 1024 * 1024).decode('utf-8'))
    except HTTPError as exc:
        if exc.code in (401, 403):
            return [], 'репозиторий закрытый или требует согласия на странице модели (вход по токену отсюда не делается)'
        if exc.code == 404:
            return [], 'такого репозитория на Hugging Face нет'
        return [], 'Hugging Face ответил ошибкой HTTP ' + str(exc.code)
    except (URLError, OSError, ValueError):
        return [], 'нет связи с huggingface.co'
    files = []
    for item in value if isinstance(value, list) else ():
        path = item.get('path') if isinstance(item, dict) else None
        if not isinstance(path, str) or not path.lower().endswith('.gguf') or item.get('type') not in (None, 'file'):
            continue
        name = path.rsplit('/', 1)[-1]
        if 'mmproj' in name.lower() or SPLIT_PART.search(name) or '/' in path:
            continue                      # an image projector, a file cut into parts, a file in a subfolder: not one model file
        size = (item.get('lfs') or {}).get('size') or item.get('size') or 0
        files.append((name, int(size)))
    if not files:
        return [], 'в репозитории нет файлов GGUF (нужен репозиторий с «GGUF» в названии, не исходные веса)'
    return sorted(files, key=lambda pair: pair[1]), ''


def gb(size):
    return ('%.1f ГБ' % (size / 1024 ** 3)) if size else '? ГБ'


def windows_homes():
    """In WSL: the Windows user folders (/mnt/c/Users/<name>), where downloads and models usually are."""
    try:
        from .llama_server import wsl
        if os.name == 'nt' or not wsl():
            return []
        users = Path('/mnt/c/Users')
        return [place for place in sorted(users.iterdir()) if place.name not in ('Public', 'Default', 'Default User', 'All Users')
                and (place / 'Desktop').is_dir()]
    except OSError:
        return []


def find_gguf(extra=(), limit=60):
    """[(path, bytes)] of GGUF files in the usual places of this computer (downloads, LM Studio, the folders given)."""
    home = Path.home()
    homes = [home] + windows_homes()
    roots = [Path(item) for item in extra] + [place / name for place in homes for name in
                                               ('Downloads', 'Загрузки', 'models', 'Models', '.lmstudio/models',
                                                '.cache/lm-studio/models', 'Desktop', 'Documents')]
    found, seen = [], set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            base_depth = len(root.parts)
            for folder, dirs, files in os.walk(str(root)):
                if len(Path(folder).parts) - base_depth >= 4:
                    dirs[:] = []
                dirs[:] = [name for name in dirs if not name.startswith('.') and name not in ('node_modules', '.git')]
                for name in files:
                    if name.lower().endswith('.gguf') and 'mmproj' not in name.lower():
                        path = Path(folder) / name
                        key = str(path).lower()
                        if key not in seen:
                            seen.add(key)
                            found.append((str(path), path.stat().st_size))
                if len(found) >= limit:
                    break
        except OSError:
            continue
    return sorted(found, key=lambda pair: pair[0].lower())[:limit]


QUOTES = (('"', '"'), ("'", "'"), ('«', '»'), ('“', '”'), ('„', '“'), ('‘', '’'))


def clean_path(text):
    """A path the way people paste it: in quotes of any kind, dragged from a Mac terminal (`My\\ Models`), from
    PowerShell (`& 'C:\\…'`), as file://…, with ~ or %USERPROFILE%."""
    value = str(text or '').strip()
    if value.startswith('& '):
        value = value[2:].strip()
    for left, right in QUOTES:
        if len(value) >= 2 and value.startswith(left) and value.endswith(right):
            value = value[1:-1].strip()
            break
    if value.lower().startswith('file://'):
        from urllib.parse import unquote, urlsplit
        value = unquote(urlsplit(value).path)
        if os.name == 'nt' and re.match(r'^/[A-Za-z]:', value):
            value = value[1:]
    value = os.path.expandvars(os.path.expanduser(value))
    if os.name != 'nt' and re.match(r'^[A-Za-z]:[\\/]', value):
        from .llama_server import local_path        # WSL: C:\\Users\\… is /mnt/c/Users/… for this process
        value = local_path(value)
    if os.name != 'nt' and '\\' in value and not os.path.exists(value):
        plain = re.sub(r'\\(.)', r'\1', value)            # a terminal escapes spaces and brackets when a file is dragged in
        if os.path.exists(plain):
            value = plain
    return Path(value)


def gguf_source(text):
    """(path, '') of the GGUF file `text` names, or (None, what is wrong in plain words). A folder gives its model
    (the first part of a split one); a name without «.gguf» finds the file with it."""
    source = clean_path(text)
    if not str(text or '').strip():
        return None, 'путь пустой'
    if not source.exists() and Path(str(source) + '.gguf').is_file():
        source = Path(str(source) + '.gguf')
    if source.is_dir() and safetensors_info(source) is not None:
        return source, ''                                 # Hugging Face weights: Ollama converts them itself
    if source.is_dir():
        try:
            files = sorted(path for path in list(source.glob('*.gguf')) + list(source.glob('*/*.gguf'))
                           if 'mmproj' not in path.name.lower())
        except OSError:
            files = []
        models = {re.sub(r'-\d{5}-of-\d{5}', '', path.name.lower()) for path in files}
        if not files:
            return None, 'в папке %s нет модели: ни файлов .gguf, ни весов .safetensors с config.json' % source
        if len(models) > 1:
            return None, 'в папке %s несколько моделей — укажите файл: %s' % (source, ', '.join(path.name for path in files[:4]))
        source = files[0]
    if not source.exists() and os.name != 'nt' and re.match(r'^[A-Za-z]:[\\/]', str(source)):
        return None, ('%s — путь Windows, а [unicore] запущен в Linux без доступа к дискам Windows. Положите файл в папку '
                      'Linux или запустите [unicore] в Windows (UNICORE.cmd)' % source)
    if not source.exists():
        parent = source.parent
        if parent.is_dir():
            try:
                near = sorted(path.name for path in parent.glob('*.gguf'))[:3]
            except OSError:
                near = []
            hint = ('в этой папке есть: ' + ', '.join(near)) if near else 'папка есть, но такого файла в ней нет'
        else:
            hint = 'нет и папки ' + str(parent)
        return None, 'файла нет по пути %s — %s' % (source, hint)
    if not source.is_file():
        return None, '%s — не файл' % source
    if not source.name.lower().endswith('.gguf'):
        if source.suffix.lower() == '.safetensors' and safetensors_info(source.parent) is not None:
            return source.parent, ''                      # one file of a Hugging Face model: the folder is the model
        return None, ('%s — это не модель (%s). Подключаются файлы .gguf и папки с весами .safetensors и config.json'
                      % (source.name, source.suffix or 'без расширения'))
    return source, ''


QUANTIZE = 'q4_K_M'          # Hugging Face weights come in 16 bits: Ollama quantizes them on import (~3.5× smaller)


def safetensors_info(folder):
    """A Hugging Face model folder (config.json + *.safetensors): {'size' after quantization, 'context', 'layers',
    'width', 'heads', 'kv_heads', 'arch'}; None when it is not one."""
    folder = Path(folder)
    try:
        weights = list(folder.glob('*.safetensors'))
        config = json.loads((folder / 'config.json').read_text(encoding='utf-8')) if weights else None
    except (OSError, ValueError):
        return None
    if not weights or not isinstance(config, dict):
        return None
    config = config.get('text_config') if isinstance(config.get('text_config'), dict) else config
    total = sum(path.stat().st_size for path in weights)
    number = lambda key: config.get(key) if isinstance(config.get(key), int) else None
    return {'size': int(total * 0.3), 'raw': total, 'name': folder.name, 'arch': str((config.get('architectures') or [''])[0]),
            'context': number('max_position_embeddings'), 'layers': number('num_hidden_layers'), 'width': number('hidden_size'),
            'heads': number('num_attention_heads'), 'kv_heads': number('num_key_value_heads') or number('num_attention_heads')}


def model_name_for(path):
    """A name Ollama accepts, from a file name: 'My Model.Q4_K_M.gguf' -> 'my-model.q4_k_m'."""
    stem = Path(path).name[:-5] if str(path).lower().endswith('.gguf') else Path(path).name
    name = re.sub(r'[^a-z0-9._-]+', '-', stem.lower()).strip('-._')[:60]
    return name or 'model'


def import_file(path, window, timeout=3600.0):
    """Give Ollama a GGUF file from this computer as a model with `window` tokens of context (it copies the file
    into its own store). Returns (model name, '') or ('', what went wrong)."""
    runner = RUNNERS[0]
    binary = program(runner)
    source, problem = gguf_source(path)
    if binary is None:
        return '', 'Ollama не найдена. ' + install_help()
    if source is None:
        return '', problem
    folder = source.is_dir()
    name = variant_name(model_name_for(source) + ':local', window)
    import tempfile
    folder = tempfile.mkdtemp(prefix='unicore-modelfile-')
    try:
        recipe = Path(folder) / 'Modelfile'
        extra = ''.join('PARAMETER %s %s\n' % item for item in power_parameters(power()).items())
        recipe.write_text('FROM ' + json.dumps(source.resolve().as_posix(), ensure_ascii=False) + '\nPARAMETER num_ctx ' + str(window)
                          + '\n' + extra, encoding='utf-8')
        environment = dict(os.environ)
        if base(runner) != 'http://127.0.0.1:11434':
            environment['OLLAMA_HOST'] = base(runner)
        done = subprocess.run([binary, 'create', name, '-f', str(recipe)] + (['--quantize', QUANTIZE] if folder else []),
                              capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, env=environment, encoding='utf-8', errors='replace',
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError) as exc:
        return '', 'ollama create не выполнилась (' + type(exc).__name__ + ')'
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if done.returncode != 0:
        said = [line.strip() for line in (done.stderr or done.stdout or '').splitlines() if line.strip()]
        return '', 'Ollama не приняла файл: ' + (said[-1][:200] if said else 'код %d' % done.returncode)
    return name, ''


def _choose(tui, title, note, rows, action, on_pick, default=None):
    """A list to pick one row from: rows = [(value, label)]; `on_pick(value)` runs after the dialog closes."""
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import RadioList
    from .tui import button, dialog
    if tui.picker is not None or tui.pending is not None:
        tui.notice('Сначала закройте открытое окно.')
        return False
    choices = RadioList(values=rows, default=default) if default is not None else RadioList(values=rows)

    def go():
        value = choices.current_value
        tui.close_theme_picker()
        on_pick(value)
    hint = Window(FormattedTextControl([('class:hint', note)]), height=3, wrap_lines=True)
    width = max(60, min(110, tui.app.output.get_size().columns - 10))
    panel = dialog(title=title, body=HSplit([hint, choices]), buttons=[button(action, handler=go),
                                                                         button('Закрыть', handler=tui.close_theme_picker)],
                   with_background=True, preferred_width=width)
    tui.picker = panel
    tui.app.layout.focus(choices)
    tui.app.invalidate()
    return True


def pull_from_hf(tui, state, repository, name):
    """/local pull <Hugging Face link>: the named file at once, else the repository's files to choose from."""
    if name:
        return _pull(tui, state, 'hf.co/' + repository + ':' + name)
    tui._toast('Смотрю файлы ' + repository + ' на Hugging Face…', 4)

    def work():
        files, problem = hf_files(repository)

        def show():
            if problem:
                tui.notice('Hugging Face · ' + repository + ': ' + problem + '.')
                return
            graphics, memory = graphics_gb(), memory_gb()
            budget = (graphics or (memory or 16) // 2) * 1024 ** 3
            rows = [(file, '%-9s %s%s' % (gb(size), file, '' if not size or size <= budget * 0.9 else '   · больше памяти: будет медленно'))
                    for file, size in files[:40]]
            note = ('Файлы модели в репозитории: чем больше файл, тем точнее модель и тем больше памяти ей нужно. '
                    'Обычный выбор — Q4_K_M. Стрелки — выбрать, Tab — к кнопкам.')
            _choose(tui, 'Скачать с Hugging Face · ' + repository, note, rows, 'Скачать',
                    lambda file: _pull(tui, state, 'hf.co/' + repository + ':' + file))
        tui._dispatch(show)
    threading.Thread(target=work, name='unicore-local-hf', daemon=True).start()
    return True


def _size_bytes(label):
    """'14 ГБ' -> bytes (the catalogue of downloads keeps sizes as text)."""
    match = re.match(r'\s*(\d+(?:[.,]\d+)?)', label or '')
    return int(float(match.group(1).replace(',', '.')) * 1024 ** 3) if match else 0


def fit_rows(hw, project=None):
    """Everything this computer could run, best first (local_fit.ranked): GGUF files found here, the models Ollama
    already has, and the downloads worth making."""
    from .local_fit import gguf_info, ranked
    candidates = []
    for path, size in find_gguf(extra=(project,) if project else ()):
        candidates.append({'kind': 'file', 'name': Path(path).name, 'path': path, 'size': size, 'info': gguf_info(path)})
    runner = RUNNERS[0]
    have = set()
    if served(runner) is not None:
        for name, size in ollama_installed(base(runner)) or ():
            if size and not is_variant(name) and 'embed' not in name.lower():
                candidates.append({'kind': 'have', 'name': name, 'size': size})
                have.add(name)
    for _need, tag, size in SUGGESTED:
        if tag not in have:
            candidates.append({'kind': 'pull', 'name': tag, 'size': _size_bytes(size)})
    return ranked(candidates, hw)


def fit_lines(hw, rows):
    from .local_fit import hardware_line, row_text
    lines = [hardware_line(hw), 'Что ему подойдёт (сверху — лучшее; оценка по размеру файла и окну, «~»):']
    lines += ['  ' + row_text(row) for row in rows] or ['  ничего не найдено']
    lines.append('Выбрать из этого списка: /models → «Подобрать модель под этот компьютер». Файл с другим окном: /local file')
    return lines


def choose_window(tui, path, on_pick):
    """The second step for a file: the context window, each size with what it costs on this computer."""
    from .local_fit import WORDS, best_window, gguf_info, hardware, hardware_line, window_label, windows_for
    source, problem = gguf_source(path)
    if source is None:
        tui.notice('Файл не подключён: ' + problem + '.')
        return False
    info = safetensors_info(source) if source.is_dir() else gguf_info(source)
    if info is None:
        tui.notice('Это не файл GGUF или он повреждён: %s.' % source)
        return False
    hw = hardware()
    rows = windows_for(info['size'], hw, info)
    best = best_window(rows)
    values = [(window, '%-5s нужно ~%.1f ГБ · %s%s' % (window_label(window), need, WORDS[kind], '   ← советую' if window == best and kind != 'no' else ''))
              for window, kind, need in rows]
    limit = ('обучена на окно до ' + window_label(info['context'])) if info.get('context') else 'предел окна в файле не указан'
    note = ('%s · %s · %s.\n%s. Окно — сколько разговора и кода модель видит за раз; '
            'больше окно — больше памяти.' % (source.name[:60], gb(info['size']) if 'raw' not in info else
                                               'веса Hugging Face %s → после сжатия %s ~%s' % (gb(info['raw']), QUANTIZE, gb(info['size'])),
                                               limit, hardware_line(hw)))
    return _choose(tui, 'Окно контекста для файла', note, values, 'Подключить', lambda window: on_pick(str(source), window), default=best)


def open_file(tui, state, argument, window):
    """/local file [path] [window]: a GGUF file of this computer as a model. Without a path — the files found here
    (each with what this computer makes of it) or a path typed by hand; then the context window."""

    def bring(path, chosen):
        if tui.__dict__.get('_local_importing'):
            tui.notice('Один файл уже подключается.')
            return
        tui._local_importing = True
        tui._toast('Подключаю файл к Ollama: он копируется в её хранилище, это минуты…', 8)

        def work():
            try:
                runner = RUNNERS[0]
                if served(runner) is None and program(runner):
                    start(runner, state, chosen)
                name, problem = import_file(path, chosen)
            finally:
                tui._local_importing = False
            if problem:
                tui.notice('Файл не подключён: ' + problem + '.')
            else:
                tui.notice('Файл подключён как модель «' + name + '» (окно %dk). Ollama держит свою копию файла: исходный '
                           'можно удалить.' % (chosen // 1024))
                tui._dispatch(lambda: open_local(tui, 'find'))
        threading.Thread(target=work, name='unicore-local-file', daemon=True).start()

    def with_window(path):
        if window:
            bring(path, window)
        else:
            choose_window(tui, path, bring)

    def typed():
        _ask(tui, 'Путь к файлу модели', 'Файл .gguf или папка модели Hugging Face (.safetensors + config.json), например '
             + ('C:\\models\\qwen.gguf' if os.name == 'nt' else '~/models/qwen.gguf') +
             '. Можно перетащить файл в окно терминала — путь вставится сам.', with_window)
    if argument.strip():
        with_window(argument)
        return True
    tui._toast('Ищу файлы .gguf и смотрю компьютер…', 3)

    def look():
        from .local_fit import gguf_info, hardware, ranked, row_text
        hw = hardware(fresh=True)
        rows = ranked([{'kind': 'file', 'name': Path(path).name, 'path': path, 'size': size, 'info': gguf_info(path)}
                       for path, size in find_gguf(extra=(tui.project,))], hw)

        def show():
            if not rows:
                tui.notice('Файлов .gguf в загрузках, документах, на рабочем столе, в ~/models и в папке LM Studio не нашёл'
                           + (' (смотрел и папки Windows)' if windows_homes() else '') + ' — укажите путь.')
                typed()
                return
            values = [('', 'Указать путь к другому файлу…')] + [(row['path'], row_text(row)[10:]) for row in rows]
            _choose(tui, 'Файл модели с этого компьютера', 'Найденные файлы GGUF, сверху — те, что этот компьютер потянет лучше. '
                    'Дальше — выбор окна контекста. Выбранный файл Ollama скопирует в своё хранилище.', values, 'Дальше',
                    lambda path: with_window(path) if path else typed(), default=rows[0]['path'])
        tui._dispatch(show)
    threading.Thread(target=look, name='unicore-local-files', daemon=True).start()
    return True


def open_fit(tui, state):
    """«Подобрать модель под этот компьютер»: one list of what is here and what is worth downloading, best first."""
    tui._toast('Смотрю компьютер и модели…', 4)

    def work():
        from .local_fit import hardware, hardware_line, row_text
        hw = hardware(fresh=True)
        rows = fit_rows(hw, tui.project)

        def pick(index):
            row = rows[index]
            if row['kind'] == 'file':
                open_file(tui, state, row['path'], None)
            elif row['kind'] == 'have':
                open_local(tui, window_label_k(row['window']))
            else:
                _pull(tui, state, row['name'])

        def show():
            note = (hardware_line(hw) + '. Сверху — что пойдёт быстро (самая способная первой), ниже — медленнее. '
                    'Оценка по размеру файла и окну; скачивание — гигабайты, один раз.')
            _choose(tui, 'Модель под этот компьютер', note, [(index, row_text(row)) for index, row in enumerate(rows)],
                    'Выбрать', pick, default=0)
        tui._dispatch(show)
    threading.Thread(target=work, name='unicore-local-fit', daemon=True).start()
    return True


def window_label_k(window):
    return '%dk' % max(MIN_WINDOW // 1024, window // 1024)


# ------------------------------------------------------------------------------------------------ inside /models

def _ask(tui, title, note, on_text):
    """One line of text from the person (a link): Enter or the button passes it on."""
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import TextArea
    from .tui import button, dialog
    if tui.picker is not None or tui.pending is not None:
        return False
    field = TextArea(multiline=False, height=1, prompt='› ')

    def go():
        text = field.text.strip()
        tui.close_theme_picker()
        if text:
            on_text(text)
    field.buffer.accept_handler = lambda _: go() or True
    hint = Window(FormattedTextControl([('class:hint', note)]), height=3, wrap_lines=True)
    panel = dialog(title=title, body=HSplit([hint, field]), buttons=[button('Дальше', handler=go),
                                                                       button('Закрыть', handler=tui.close_theme_picker)],
                   with_background=True, preferred_width=max(60, min(100, tui.app.output.get_size().columns - 10)))
    tui.picker = panel
    tui.app.layout.focus(field)
    tui.app.invalidate()
    return True


def picker_action(tui, name):
    """A row of «На этом компьютере» in /models was chosen: find, suggest, hf, file."""
    from .doctor import _state_dir
    state = _state_dir(tui)
    tui.close_theme_picker()                      # the list of models gives way; it comes back with the result
    if name == 'download':                        # the live «качается N%» row: reopen «Загрузка модели»
        from . import download_ui
        return download_ui.open_dialog(tui)
    if name == 'find':
        return open_local(tui, 'find')
    if name == 'hf':
        def link(text):
            found = hf_reference(text)
            if found is None:
                tui.notice('Это не ссылка Hugging Face. Нужна вида https://huggingface.co/автор/модель-GGUF '
                           '(страница модели или прямая ссылка на файл .gguf).')
                return
            pull_from_hf(tui, state, found[0], found[1])
        return _ask(tui, 'Скачать по ссылке Hugging Face',
                    'Вставьте ссылку на страницу модели с файлами GGUF (обычно в названии есть «GGUF») или на сам файл .gguf. '
                    'Покажу файлы и их размер; скачивает Ollama, только открытые репозитории.', link)
    if name == 'file':
        return open_file(tui, state, '', None)
    if name == 'server':
        from .llama_ui import open_setup
        return open_setup(tui)
    if name == 'suggest':
        return open_fit(tui, state)
    return False


# ------------------------------------------------------------------------------------------------ the launcher

ACTIONS = (
    ('find', 'Найти и подключить', 'Ollama, LM Studio, llama.cpp', '◉'),
    ('suggest', 'Что потянет компьютер', 'модели под память и видеокарту', '◆'),
    ('hf', 'Скачать по ссылке', 'Hugging Face · файлы GGUF', '↓'),
    ('file', 'Свой файл .gguf', 'с диска, окно контекста на выбор', '□'),
    ('server', 'Свой llama-server', '[unicore] держит его сам', '▸'),
    ('power', 'Мощность', '', '⚡'),
    ('stop', 'Остановить', 'сервер, запущенный здесь', '■'),
    ('status', 'Подробно', 'что запущено и где', 'i'),
)


def installed_models():
    """[(runner title, model, size label)] of what this computer has — quick: only the servers that already answer."""
    out = []
    for runner in RUNNERS:
        url = base(runner)
        if runner['key'] == 'ollama':
            found = ollama_installed(url)
            if found is None:
                continue
            for name, size in found:
                if not is_variant(name) and 'embed' not in name.lower():
                    out.append((runner['title'], name, gb(size) if size else ''))
            continue
        models = served(runner)
        for name in models or ():
            if 'embed' not in name.lower():
                out.append((runner['title'], name, ''))
    return out


def open_launcher(tui, state):
    """/local: the models of this computer and what can be done with them, as tiles."""
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from .tiles_ui import Tiles
    from .tui import button, dialog
    if tui.picker is not None or tui.pending is not None:
        tui.notice('Сначала закройте открытое окно.')
        return False
    palette = lambda: getattr(tui.ui, 'palette', {})
    info = {'line': 'Смотрю, что есть на этом компьютере…'}

    def act(key):
        if key == 'power':
            tui.close_theme_picker()
            set_power(tui, 'normal' if power() == 'max' else 'max')
            return open_launcher(tui, state)
        if key == 'status':
            tui.close_theme_picker()
            return open_local(tui, 'status')
        if key == 'stop':
            tui.close_theme_picker()
            return open_local(tui, 'stop')
        return picker_action(tui, key)

    def run(key):
        if key is None:
            return
        if tui.state.busy:
            tui.notice('Модель сменится после текущей задачи: /local ещё раз, когда она закончится.')
            return
        tui.close_theme_picker()
        _connect(tui, state, None, prefer=key.split('\t', 1)[1])

    def actions():
        return [(key, title, (POWER[power()] + ' · Enter — сменить') if key == 'power' else line, mark)
                for key, title, line, mark in ACTIONS]
    models = Tiles([(None, 'Ищу модели…', 'Ollama · LM Studio · llama.cpp', '')], run, palette)
    doing = Tiles(actions(), act, palette)
    head = Window(FormattedTextControl(lambda: [('class:hint', ' ' + info['line'])]), height=1, dont_extend_height=True)
    label = lambda text: Window(FormattedTextControl([('class:header', ' ' + text)]), height=1, dont_extend_height=True)
    width = max(40, min(4 * 30 + 6, tui.app.output.get_size().columns - 6))
    panel = dialog(title='Свои нейросети', body=HSplit([head, label('Модели этого компьютера'), models,
                                                         label('Что сделать'), doing]),
                   buttons=[button('Закрыть', handler=tui.close_theme_picker)], with_background=True, preferred_width=width)
    tui.picker = panel
    tui._picker_floats = panel
    tui.app.layout.focus(models)
    tui.app.invalidate()

    def look():
        from .local_fit import hardware, hardware_line
        try:
            found = installed_models()
            line = hardware_line(hardware())
        except Exception as exc:  # noqa: BLE001 - the tiles still work without the list
            found, line = [], 'Не удалось посмотреть модели: ' + type(exc).__name__

        def show():
            if tui.picker is not panel:
                return
            if found:
                models.set_items([(title + '\t' + name, name, title + (' · ' + size if size else ''), '▶')
                                  for title, name, size in found[:16]])
                info['line'] = line + ' · Enter или клик по модели — работать на ней'
            else:
                models.set_items([('find', 'Моделей не видно', 'Enter — найти или запустить сервер', '◉')])
                models.on_enter = act
                info['line'] = line + ' · ни Ollama, ни LM Studio сейчас не отвечают'
            tui.app.invalidate()
        tui._dispatch(show)
    threading.Thread(target=look, name='unicore-local-look', daemon=True).start()
    return True
