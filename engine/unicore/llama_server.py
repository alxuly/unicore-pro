"""Your own llama.cpp server, kept by [unicore] (2.12: «чтобы можно было указать файл и юникор сам держал»).

The person gives the llama-server program and the .gguf file (or the .cmd/.bat/.sh they already start it with —
its `set "M=…"` lines and its llama-server line are read), a port, a name and the parameters. [unicore] then:
- starts the server when a window opens and nothing answers on that port (another window's or a hand-started
  server on it is used as it is: never a second one);
- watches it every few seconds (/health: loading → ready); when the server it started exits, starts it again after
  5, 15, 30, 60, 120 s, and gives up after 6 tries in 15 minutes, with the end of its log;
- connects the conversation to it (a «llama.cpp · свой сервер» entry in /models, the model under its name);
- when [unicore] closes: leaves it running (the model stays loaded for the next window) or stops it — the setting.

Two modes (2.12 «обычный и что модель тупо всю мощность компьютера»):
- «Обычный» — the computer stays responsive: about a quarter of the processor's threads for generation and half
  for the prompt, the server below normal priority;
- «Максимум» — everything for the model: the person's own -t/-tb (else all physical cores / all threads), every
  layer on the graphics card (-ngl 99 unless given), high priority. A mode change restarts the server.

In WSL the program may be a Windows one (C:\\…\\llama-server.exe): it is started through WSL's interop, the model
path is handed to it in Windows form, and the Windows numbers are what «Состояние модели» shows.
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

CONFIG = 'llama-server.json'
LOG = 'llama-server.log'
LOG_LIMIT = 20 * 1024 * 1024
BACKOFF = (5, 15, 30, 60, 120)
GIVE_UP = (6, 15 * 60)                # this many restarts within these seconds
DEFAULT_ARGS = '-ngl 99 -c 32768 -np 1 -fa on --jinja'
MODES = {'normal': 'Обычный', 'max': 'Максимум'}


def _power():
    """The mode a new server starts in: the power setting of the local models («/local power»)."""
    try:
        from . import runtime_settings
        value = runtime_settings.get('local_power')
    except Exception:  # noqa: BLE001
        value = None
    return value if value in MODES else 'normal'
OWN = ('-m', '--model', '--host', '--port', '-a', '--alias')     # set from the fields, never twice
_opener = build_opener(ProxyHandler({}))


# ------------------------------------------------------------------ settings

def folder(state):
    return Path(state) / 'local'


def load(state):
    try:
        data = json.loads((folder(state) / CONFIG).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {'binary': str(data.get('binary') or ''), 'model': str(data.get('model') or ''),
            'port': int(data.get('port') or 8081) if str(data.get('port') or '8081').isdigit() else 8081,
            'alias': str(data.get('alias') or ''), 'args': str(data.get('args') if data.get('args') is not None else DEFAULT_ARGS),
            'mode': data.get('mode') if data.get('mode') in MODES else _power(),
            'on_exit': data.get('on_exit') if data.get('on_exit') in ('keep', 'stop') else 'keep',
            'enabled': bool(data.get('enabled'))}


def save(state, config):
    place = folder(state)
    place.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = place / (CONFIG + '.tmp')
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, place / CONFIG)


def configured(config):
    return bool(config.get('enabled') and config.get('binary') and config.get('model'))


def alias_for(config):
    if config.get('alias'):
        return config['alias']
    stem = re.split(r'[\\/]', config.get('model') or 'model')[-1]
    stem = re.sub(r'(-0000\d-of-0000\d)?\.gguf$', '', stem, flags=re.I)
    return re.sub(r'[^A-Za-z0-9._-]+', '-', stem)[:48] or 'local'


def url(config):
    return 'http://127.0.0.1:%d' % int(config.get('port') or 8081)


# ------------------------------------------------------------------ paths (WSL ⇄ Windows)

def wsl():
    try:
        with open('/proc/sys/kernel/osrelease', encoding='ascii') as handle:
            return 'microsoft' in handle.read().lower()
    except OSError:
        return False


WINDOWS_PATH = re.compile(r'^[A-Za-z]:[\\/]')


def local_path(text):
    """The path as this process sees it: in WSL «C:\\x\\y» is /mnt/c/x/y; ~ is expanded."""
    text = str(text or '').strip().strip('"').strip("'")
    if WINDOWS_PATH.match(text) and os.name != 'nt' and wsl():
        return '/mnt/' + text[0].lower() + '/' + text[3:].replace('\\', '/')
    return os.path.expanduser(text)


def windows_path(text):
    """A path for a Windows program started from WSL: /mnt/c/x → C:\\x (a Windows path stays as it is)."""
    text = str(text or '').strip().strip('"').strip("'")
    match = re.match(r'^/mnt/([a-zA-Z])/(.*)$', text)
    if match:
        return match.group(1).upper() + ':\\' + match.group(2).replace('/', '\\')
    return text


def windows_program(config):
    """True when the server is a Windows .exe started from WSL."""
    return os.name != 'nt' and wsl() and str(config.get('binary') or '').lower().endswith('.exe')


# ------------------------------------------------------------------ a .cmd / .bat / .sh the person starts it with

def expand(part, values):
    part = re.sub(r'%([A-Za-z_][A-Za-z0-9_]*)%', lambda m: values.get(m.group(1), m.group(0)), part)
    part = re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', lambda m: values.get(m.group(1), m.group(0)), part)
    return re.sub(r'\$([A-Za-z_][A-Za-z0-9_]*)', lambda m: values.get(m.group(1), m.group(0)), part)


def from_script(text):
    """{binary, model, port, alias, args} read from a start script, or None. `set "M=…"`, `set M=…` and `M=…` lines
    are expanded into %M%, $M and ${M}; the line that runs llama-server gives the rest."""
    values = {}
    command = None
    for raw in str(text or '').splitlines():
        line = raw.strip()
        match = (re.match(r'(?i)^set\s+"([A-Za-z_][A-Za-z0-9_]*)=(.*)"\s*$', line)
                 or re.match(r'(?i)^set\s+([A-Za-z_][A-Za-z0-9_]*)=(.*)$', line)
                 or re.match(r'^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$', line))
        if match:
            values[match.group(1)] = match.group(2).strip().strip('"').strip("'")
            continue
        if 'llama-server' in expand(line, values).lower() and not line.lower().startswith(('echo', 'rem', '#', 'if ', '::', '@echo')):
            command = line
    if command is None:
        return None
    command = expand(command, values)
    words = [word.strip('"') for word in re.findall(r'"[^"]*"|\S+', command)]
    if words and words[0].lower() in ('exec', 'start', 'call'):
        words = words[1:]
    if not words:
        return None
    found = {'binary': words[0], 'model': '', 'port': 8081, 'alias': ''}
    rest = []
    index = 1
    while index < len(words):
        word = words[index]
        value = words[index + 1] if index + 1 < len(words) else ''
        if word in ('-m', '--model'):
            found['model'] = value; index += 2; continue
        if word == '--port' and value.isdigit():
            found['port'] = int(value); index += 2; continue
        if word in ('-a', '--alias'):
            found['alias'] = value; index += 2; continue
        if word == '--host':
            index += 2; continue
        rest.append(word)
        index += 1
    found['args'] = ' '.join(shlex.quote(word) if ' ' in word else word for word in rest)
    return found


# ------------------------------------------------------------------ the command line

def _strip(words, names):
    out, index = [], 0
    while index < len(words):
        if words[index] in names:
            index += 2
            continue
        out.append(words[index])
        index += 1
    return out


def _has(words, *names):
    return any(word in names for word in words)


def threads_for(mode, logical=None):
    """(-t, -tb) for a mode: «Максимум» — physical cores (about half the threads) and every thread; «Обычный» — a
    quarter and a half, so the computer stays responsive."""
    logical = logical or os.cpu_count() or 4
    if mode == 'max':
        return max(1, logical // 2), max(1, logical)
    return max(1, logical // 4), max(1, logical // 2)


def command(config, logical=None):
    """The argv that starts the server (the program first)."""
    try:
        words = shlex.split(config.get('args') or '')
    except ValueError:
        words = (config.get('args') or '').split()
    words = _strip(words, OWN)
    mode = config.get('mode') or 'normal'
    threads, batch = threads_for(mode, logical)
    if mode == 'max':
        if not _has(words, '-t', '--threads'):
            words += ['-t', str(threads)]
        if not _has(words, '-tb', '--threads-batch'):
            words += ['-tb', str(batch)]
        if not _has(words, '-ngl', '--gpu-layers', '--n-gpu-layers'):
            words += ['-ngl', '99']
    else:
        words = _strip(words, ('-t', '--threads', '-tb', '--threads-batch')) + ['-t', str(threads), '-tb', str(batch)]
    model = windows_path(config['model']) if windows_program(config) else local_path(config['model'])
    return [local_path(config['binary']), '-m', model, '-a', alias_for(config), '--host', '127.0.0.1',
            '--port', str(int(config.get('port') or 8081)), *words]


def window(config):
    """The context window from -c / --ctx-size, or None."""
    words = (config.get('args') or '').split()
    for name in ('-c', '--ctx-size'):
        if name in words:
            index = words.index(name)
            if index + 1 < len(words) and words[index + 1].isdigit() and int(words[index + 1]) > 0:
                return int(words[index + 1])
    return None


def problems(config):
    """What stops the server from starting, in words; [] when it can start."""
    found = []
    binary = local_path(config.get('binary'))
    if not binary:
        found.append('не указана программа llama-server')
    elif not (os.path.isfile(binary) or shutil.which(binary)):
        found.append('программа не найдена: ' + config.get('binary'))
    model = local_path(config.get('model'))
    if not model:
        found.append('не указан файл модели .gguf')
    elif not os.path.isfile(model):
        found.append('файл модели не найден: ' + config.get('model'))
    return found


# ------------------------------------------------------------------ the server

def health(config, timeout=1.5):
    """'ready' / 'loading' / None (nothing answers), from llama-server's /health."""
    try:
        with _opener.open(Request(url(config) + '/health'), timeout=timeout) as response:
            return 'ready' if response.status == 200 else 'loading'
    except HTTPError as exc:
        return 'loading' if exc.code == 503 else 'ready'
    except (URLError, OSError, ValueError):
        return None


def props(config, timeout=2.0):
    """The server's /props (n_ctx, the model file) or {}."""
    try:
        with _opener.open(Request(url(config) + '/props'), timeout=timeout) as response:
            data = json.loads(response.read(1_000_000).decode('utf-8'))
            return data if isinstance(data, dict) else {}
    except (URLError, OSError, ValueError):
        return {}


def _windows_listener_pid(port):
    """The Windows process listening on the port (WSL → powershell.exe), or None."""
    shell = shutil.which('powershell.exe') or '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        done = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-Command',
                               '(Get-NetTCPConnection -LocalPort %d -State Listen -ErrorAction SilentlyContinue | '
                               'Select-Object -First 1).OwningProcess' % int(port)],
                              capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (done.stdout or '').strip()
    return int(text) if text.isdigit() else None


def _windows_priority(port, mode):
    """Set the Windows server's priority (started from WSL, Popen cannot): High for «Максимум», BelowNormal else."""
    pid = _windows_listener_pid(port)
    if pid is None:
        return False
    shell = shutil.which('powershell.exe') or '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
    level = 'High' if mode == 'max' else 'BelowNormal'
    try:
        subprocess.run([shell, '-NoProfile', '-NonInteractive', '-Command',
                        '(Get-Process -Id %d).PriorityClass = "%s"' % (pid, level)],
                       capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


class Keeper:
    """Starts, watches and restarts one server for this state folder."""

    def __init__(self, state):
        self.state = Path(state)
        self.config = load(state)
        self.process = None
        self.owned = False                # started by this window (only then restarted or stopped)
        self.status = 'off'
        self.since = None
        self.restarts = []
        self.error = ''
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.thread = None
        self.closed = False
        self.prioritized = False
        self.listeners = []               # callables(status) — the interface refreshes

    # -------------------------------------------------- what the person sees
    def describe(self):
        words = {'off': 'не настроен', 'starting': 'запускается', 'loading': 'загружает модель', 'ready': 'работает',
                 'crashed': 'упал — перезапускаю', 'failed': 'не запускается', 'foreign': 'работает (запущен не здесь)',
                 'stopped': 'остановлен'}
        return words.get(self.status, self.status)

    def log_tail(self, lines=12):
        try:
            data = (folder(self.state) / LOG).read_bytes()[-12000:]
        except OSError:
            return ''
        rows = [row for row in data.decode('utf-8', errors='replace').splitlines() if row.strip()]
        return '\n'.join(rows[-lines:])

    def _set(self, status, error=''):
        changed = status != self.status
        self.status = status
        if error:
            self.error = error
        if changed:
            self.since = time.monotonic()
            for listener in list(self.listeners):
                try:
                    listener(status)
                except Exception:  # noqa: BLE001 - display only
                    pass

    # -------------------------------------------------- start / stop
    def start(self):
        with self.lock:
            self.config = load(self.state)
            found = problems(self.config)
            if found:
                self._set('failed', '; '.join(found))
                return False
            if health(self.config) is not None:
                self.owned = self.process is not None and self.process.poll() is None
                self._set('foreign' if not self.owned else 'loading')
                return True
            argv = command(self.config)
            place = folder(self.state)
            place.mkdir(mode=0o700, parents=True, exist_ok=True)
            log_path = place / LOG
            try:
                if log_path.exists() and log_path.stat().st_size > LOG_LIMIT:
                    os.replace(log_path, place / (LOG + '.1'))
            except OSError:
                pass
            options = {'stdin': subprocess.DEVNULL, 'close_fds': True}
            if os.name == 'nt':
                priority = (getattr(subprocess, 'HIGH_PRIORITY_CLASS', 0) if self.config['mode'] == 'max'
                            else getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0))
                options['creationflags'] = (getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'DETACHED_PROCESS', 0)
                                            | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0) | priority)
            else:
                options['start_new_session'] = True
                if self.config['mode'] != 'max' and shutil.which('nice') and not windows_program(self.config):
                    argv = ['nice', '-n', '10'] + argv
            try:
                with open(log_path, 'ab') as log:
                    log.write(('\n=== %s · %s · %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), MODES[self.config['mode']],
                                                          ' '.join(argv))).encode('utf-8', 'replace'))
                    log.flush()
                    self.process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, **options)
            except (OSError, ValueError) as exc:
                self._set('failed', 'не запустился: ' + str(exc))
                return False
            self.owned = True
            self.prioritized = False
            self._record()
            self._set('starting')
            return True

    def _record(self):
        try:
            (folder(self.state) / 'llama-server.pid').write_text(json.dumps(
                {'pid': self.process.pid, 'port': self.config['port'], 'at': time.time()}), encoding='utf-8')
        except OSError:
            pass

    def stop(self, wait=15.0):
        with self.lock:
            process, self.process = self.process, None
            owned, self.owned = self.owned, False
            if process is not None and process.poll() is None:
                try:
                    if os.name == 'nt':
                        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True, timeout=10,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    else:
                        os.killpg(process.pid, signal.SIGTERM)
                except (OSError, subprocess.SubprocessError):
                    pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and health(self.config, 0.8) is not None:
                if windows_program(self.config) and (owned or process is not None):
                    pid = _windows_listener_pid(self.config['port'])      # the Windows side outlived WSL's interop
                    if pid is not None:
                        subprocess.run(['taskkill.exe', '/PID', str(pid), '/T', '/F'], capture_output=True, timeout=10)
                time.sleep(0.5)
            if process is not None:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL) if os.name != 'nt' else process.kill()
                    except OSError:
                        pass
            try:
                (folder(self.state) / 'llama-server.pid').unlink()
            except OSError:
                pass
            self.restarts.clear()
            self._set('stopped')
            return health(self.config, 0.8) is None

    def restart(self):
        self.stop()
        self.restarts.clear()
        return self.start()

    # -------------------------------------------------- the watch
    def run(self):
        """Begin keeping the server (a thread); returns at once."""
        if self.thread is not None and self.thread.is_alive():
            self.wake.set()
            return
        self.closed = False
        self.thread = threading.Thread(target=self._watch, name='unicore-llama-keeper', daemon=True)
        self.thread.start()

    def _watch(self):
        if not configured(load(self.state)):
            self._set('off')
            return
        self.start()
        while not self.closed:
            self.wake.wait(3.0)
            self.wake.clear()
            if self.closed:
                break
            with self.lock:
                if self.status in ('stopped', 'off'):
                    continue
                answer = health(self.config)
                alive = self.process is not None and self.process.poll() is None
                if answer == 'ready':
                    self._set('ready' if self.owned else 'foreign')
                    if self.owned and windows_program(self.config) and not self.prioritized:
                        self.prioritized = _windows_priority(self.config['port'], self.config['mode'])
                    continue
                if answer == 'loading':
                    self._set('loading' if self.owned else 'foreign')
                    continue
                if alive:
                    continue                      # starting: the port is not open yet
                if not self.owned and self.status == 'foreign':
                    self.owned = False            # the other window's server went away: ours from now on
                code = self.process.returncode if self.process is not None else None
                now = time.time()
                self.restarts = [moment for moment in self.restarts if now - moment < GIVE_UP[1]]
                if len(self.restarts) >= GIVE_UP[0]:
                    self._set('failed', 'перезапускался %d раз за 15 минут; конец журнала:\n%s' % (GIVE_UP[0], self.log_tail(8)))
                    continue
                delay = BACKOFF[min(len(self.restarts), len(BACKOFF) - 1)]
                self._set('crashed', 'сервер завершился (код %s); перезапуск через %d с' % (code, delay))
            if self.wake.wait(delay) and self.closed:
                break
            self.wake.clear()
            with self.lock:
                if self.status == 'crashed':
                    self.restarts.append(time.time())
                    self.start()

    def close(self):
        """[unicore] is closing: stop the server when the setting says so (and it is ours)."""
        self.closed = True
        self.wake.set()
        if self.owned and load(self.state).get('on_exit') == 'stop':
            self.stop(wait=8.0)


_keepers = {}
_keepers_lock = threading.Lock()


def keeper(state):
    key = str(Path(state).resolve()) if state else ''
    with _keepers_lock:
        if key not in _keepers:
            _keepers[key] = Keeper(state)
        return _keepers[key]


def close_all():
    with _keepers_lock:
        items = list(_keepers.values())
    for item in items:
        try:
            item.close()
        except Exception:  # noqa: BLE001 - exit never fails on this
            pass
