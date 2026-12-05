"""[unicore] from a phone or another computer (4.12): `unicore remote`.

The same window mode the desktop app uses (web_shell.Hub: the real full-screen [unicore] running headless), but
listening on this computer's Tailscale address instead of 127.0.0.1, and serving the window itself (the bundled
web interface), so a phone opens it in its browser — or in the unicore pro app — and works in this computer's
sessions, files, models and tools. Tailscale carries the traffic encrypted between your own devices; nothing is
opened to the internet.

Who may connect:
- a device is paired once: `unicore remote` shows a 6-digit code; the phone opens the address, types the code and
  gets its own key (kept by the phone; here only its SHA-256). The code is good for one device and 10 minutes;
  five wrong codes replace it and lock pairing for a minute;
- every paired device is listed (`unicore remote devices`) and can be revoked (`unicore remote revoke N`);
- by default the server binds only to a Tailscale address (100.64.0.0/10). Another address must be named
  (`--host 192.168.1.5`, or UNICORE_REMOTE_HOST): a home network is not encrypted, the terminal says so.

Two [unicore] live on one computer: the terminal one and the unicore pro app. Each can be opened (`unicore remote`
on port 8765; `--pro`, or the app's «Удалённый доступ», on 8766): the phone sees which one it is talking to, can
jump to the other, and keeps its key and its own window settings per address. Sessions, memory and the paired
devices are common to both, as they are on the computer.

A paired device can do what the person at this computer can: ask the agent to edit files and run commands, with the
same permission modes and approvals. SECURE is switched on for the remote session unless `--no-secure` is given.
"""
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

CODE_SECONDS = 600
CODE_TRIES = 5
LOCK_SECONDS = 60
DEFAULT_PORT = 8765                 # `unicore remote`; `--pro` (the unicore pro app's sessions) listens on the next one
PRO_PORT = 8766
BEAT_SECONDS = 4                    # how often a running remote says «I am here» (running-<flavor>.json)
TAILNET = ipaddress.ip_network('100.64.0.0/10')


def _digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class Devices:
    """Paired devices: state/remote/devices.json, readable by you only; the keys themselves are never stored."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.path = self.folder / 'devices.json'
        self.lock = threading.Lock()

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return []
        return [item for item in data if isinstance(item, dict) and isinstance(item.get('hash'), str)] if isinstance(data, list) else []

    def _write(self, items):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.path.with_name('devices.%d.tmp' % os.getpid())
        temporary.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding='utf-8')
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)

    def listing(self):
        with self.lock:
            return [{key: item.get(key) for key in ('id', 'name', 'created', 'seen')} for item in self._read()]

    def add(self, name):
        token = secrets.token_urlsafe(32)
        name = ' '.join(''.join(c for c in str(name or '') if c.isprintable()).split())[:60] or 'Устройство'
        with self.lock:
            items = self._read()
            ident = max([int(item.get('id') or 0) for item in items] or [0]) + 1
            items.append({'id': ident, 'name': name, 'hash': _digest(token), 'created': int(time.time()), 'seen': int(time.time())})
            self._write(items[-50:])
        return token

    def check(self, token):
        """The device this key belongs to, or None. Marks it seen (at most once a minute)."""
        if not token or len(token) > 200:
            return None
        wanted = _digest(token)
        with self.lock:
            items = self._read()
            for item in items:
                if secrets.compare_digest(item['hash'], wanted):
                    now = int(time.time())
                    if now - int(item.get('seen') or 0) > 60:
                        item['seen'] = now
                        try:
                            self._write(items)
                        except OSError:
                            pass
                    return item
        return None

    def revoke(self, ident):
        with self.lock:
            items = self._read()
            kept = [item for item in items if str(item.get('id')) != str(ident)]
            if len(kept) == len(items):
                return False
            self._write(kept)
            return True


class Pairing:
    """The one-time code a new device types. Thread-safe."""

    def __init__(self, announce=None):
        self.lock = threading.Lock()
        self.announce = announce
        self.locked_until = 0.0
        self._new()

    def _new(self):
        self.code = '%06d' % secrets.randbelow(1_000_000)
        self.made = time.monotonic()
        self.tries = 0

    def current(self):
        with self.lock:
            if time.monotonic() - self.made > CODE_SECONDS:
                self._new()
            return self.code

    def take(self, given):
        """True when `given` is the code (it is then replaced). Raises ValueError with what to tell the person."""
        given = re.sub(r'\D', '', str(given or ''))
        with self.lock:
            now = time.monotonic()
            if now < self.locked_until:
                raise ValueError('Слишком много неверных кодов. Подождите минуту и возьмите новый код на компьютере.')
            if now - self.made > CODE_SECONDS:
                self._new()
            if len(given) == 6 and secrets.compare_digest(given, self.code):
                self._new()
                fresh = self.code
            else:
                self.tries += 1
                if self.tries >= CODE_TRIES:
                    self._new()
                    self.locked_until = now + LOCK_SECONDS
                    fresh = self.code
                    if callable(self.announce):
                        self.announce(fresh, 'пять неверных попыток — код заменён')
                    raise ValueError('Слишком много неверных кодов. Подождите минуту и возьмите новый код на компьютере.')
                raise ValueError('Код не подошёл. Он показан на компьютере, в окне «unicore remote».')
        if callable(self.announce):
            self.announce(fresh, 'устройство подключено — следующему нужен новый код')
        return True


# ------------------------------------------------------------------ addresses

def _tailscale_binary():
    found = shutil.which('tailscale')
    if found:
        return found
    for place in ('/Applications/Tailscale.app/Contents/MacOS/Tailscale', r'C:\Program Files\Tailscale\tailscale.exe',
                  r'C:\Program Files (x86)\Tailscale IPN\tailscale.exe'):
        if os.path.isfile(place):
            return place
    return None


def _run(command, timeout=4):
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return ''
    return done.stdout if done.returncode == 0 else ''


def is_tailnet(address):
    try:
        return ipaddress.ip_address(address) in TAILNET
    except ValueError:
        return False


def tailnet_address():
    """(100.x.y.z, name.tailnet.ts.net or '') of this computer in Tailscale, or ('', '')."""
    binary = _tailscale_binary()
    address, name = '', ''
    if binary:
        for line in _run([binary, 'ip', '-4']).split():
            if is_tailnet(line.strip()):
                address = line.strip()
                break
        try:
            status = json.loads(_run([binary, 'status', '--json']) or '{}')
            name = str((status.get('Self') or {}).get('DNSName') or '').rstrip('.')
        except ValueError:
            name = ''
    if not address:                                   # no CLI (the App Store build): look at the interfaces
        text = ''
        for command in (['ifconfig'], ['/sbin/ifconfig'], ['ip', '-4', 'addr'], ['/sbin/ip', '-4', 'addr'], ['/usr/sbin/ip', '-4', 'addr'], ['ipconfig']):
            text = _run(command)                      # the app starts us with a short PATH: absolute places too
            if text:
                break
        for found in re.findall(r'\b(100\.\d{1,3}\.\d{1,3}\.\d{1,3})\b', text):
            if is_tailnet(found):
                address = found
                break
    return address, name


def usage():
    return ('unicore remote [папка проекта] [--pro] [--port 8765] [--host АДРЕС] [--no-secure]\n'
            '  открыть [unicore] этого компьютера для телефона или другого компьютера через Tailscale\n'
            '  --pro — как окно unicore pro (Workflow и Pro доступны), порт 8766: рядом с обычным, со своими настройками на телефоне\n'
            'unicore remote devices            — подключённые устройства\n'
            'unicore remote revoke НОМЕР       — отозвать доступ устройства')


def state_folder():
    from .web_shell import app_home
    return app_home() / 'state' / 'remote'


def _running_path(flavor):
    return Path(os.environ.get('UNICORE_REMOTE_DIR') or state_folder()) / ('running-%s.json' % ('pro' if flavor == 'pro' else 'unicore'))


def publish(flavor, host, name, port, code):
    """A running remote tells the other [unicore] windows of this computer where it listens and its current code
    (a file readable by you only, next to the paired devices). Rewritten every few seconds: a stale one is ignored."""
    path = _running_path(flavor)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.%d.tmp' % os.getpid())
        temporary.write_text(json.dumps({'flavor': flavor, 'host': host, 'name': name, 'port': port, 'code': code,
                                         'pid': os.getpid(), 'time': time.time()}), encoding='utf-8')
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    except OSError:
        pass


def withdraw(flavor):
    path = _running_path(flavor)
    try:
        if json.loads(path.read_text(encoding='utf-8')).get('pid') == os.getpid():
            path.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def running(codes=True):
    """The remotes open on this computer right now: [{flavor, address, name, port, code}]."""
    found = []
    for flavor in ('unicore', 'pro'):
        try:
            item = json.loads(_running_path(flavor).read_text(encoding='utf-8'))
            fresh = time.time() - float(item.get('time') or 0) < BEAT_SECONDS * 3
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if fresh and os.name != 'nt':                  # closed without a goodbye a moment ago
            try:
                os.kill(int(item.get('pid') or 0), 0)
            except (OSError, ValueError, TypeError):
                fresh = False
        if fresh:
            found.append({'flavor': flavor, 'address': str(item.get('host') or ''), 'name': str(item.get('name') or ''),
                          'port': int(item.get('port') or 0), 'code': str(item.get('code') or '') if codes else ''})
    return found


def _free_port(host, wanted):
    """`wanted`, or the next free one after it (another remote may hold it)."""
    if not wanted:
        return 0
    for port in range(wanted, wanted + 10):
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            probe.close()
    return wanted


def _leave_with_parent():
    """Started by a window (Child below): when that window goes, so does the access it opened."""
    def watch():
        try:
            while sys.stdin.buffer.read(4096):
                pass
        except (OSError, ValueError):
            pass
        withdraw(os.environ.get('UNICORE_FLAVOR') or 'unicore')
        os._exit(0)
    threading.Thread(target=watch, name='unicore-remote-parent', daemon=True).start()


class Child:
    """«Удалённый доступ» switched on from a window (the unicore pro app): `unicore remote` as its own process,
    closed together with the window."""

    def __init__(self):
        self.process = None
        self.flavor = ''
        self.said = []
        self.lock = threading.Lock()

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def start(self, project, pro=False, wait=25):
        with self.lock:
            if self.alive():
                return
            flavor = 'pro' if pro else 'unicore'
            if any(item['flavor'] == flavor for item in running()):
                return                                  # opened elsewhere (a terminal): nothing to start
            env = dict(os.environ)
            for name in ('UNICORE_SERVE_READY', 'UNICORE_SERVE_TOKEN', 'UNICORE_SERVE_HOST', 'UNICORE_FLAVOR'):
                env.pop(name, None)
            env['PYTHONPATH'] = os.pathsep.join([str(Path(__file__).resolve().parent.parent)] + ([env['PYTHONPATH']] if env.get('PYTHONPATH') else []))
            env['PYTHONUTF8'] = '1'
            command = [sys.executable, '-m', 'unicore', 'remote', str(project), '--child'] + (['--pro'] if pro else [])
            extra = {'creationflags': 0x08000000} if os.name == 'nt' else {}        # no console window
            self.said = []
            self.flavor = flavor
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                            env=env, cwd=str(project), **extra)
            process, said = self.process, self.said

            def listen():
                for raw in iter(process.stderr.readline, b''):
                    said.append(raw.decode('utf-8', 'replace').rstrip())
                    del said[:-40]
            threading.Thread(target=listen, name='unicore-remote-child', daemon=True).start()
            deadline = time.time() + wait
            while time.time() < deadline:
                if process.poll() is not None:
                    time.sleep(0.2)
                    self.process = None
                    raise ValueError('\n'.join(line for line in said if line.strip()) or 'Удалённый доступ не запустился.')
                if any(item['flavor'] == flavor for item in running()):
                    return
                time.sleep(0.2)
            self.stop_locked()
            raise ValueError('Удалённый доступ не ответил за %d секунд.' % wait)

    def stop_locked(self):
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            try:
                process.stdin.close()                   # it leaves by itself (and removes its «running» note)
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()

    def stop(self):
        with self.lock:
            self.stop_locked()


def web_folder():
    """The window's files shipped with [unicore] (webui/), or None."""
    folder = Path(__file__).resolve().parent / 'webui'
    return folder if (folder / 'index.html').is_file() else None


def main(argv, run):
    """`unicore remote …`; `run(argv)` is the ordinary entry (cli._main)."""
    argv = list(argv)
    devices = Devices(state_folder())
    if argv[:1] == ['devices']:
        items = devices.listing()
        if not items:
            print('Подключённых устройств нет.')
        for item in items:
            print('%3d  %-30s подключено %s · было на связи %s' % (
                item['id'], item['name'], time.strftime('%d.%m.%Y', time.localtime(item.get('created') or 0)),
                time.strftime('%d.%m %H:%M', time.localtime(item.get('seen') or 0))))
        return 0
    if argv[:1] == ['revoke']:
        if len(argv) != 2:
            print(usage(), file=sys.stderr)
            return 2
        done = devices.revoke(argv[1])
        print('Доступ отозван.' if done else 'Нет устройства с таким номером: unicore remote devices')
        return 0 if done else 1
    port, host, secure, project, pro, child = None, os.environ.get('UNICORE_REMOTE_HOST') or '', True, None, False, False
    index = 0
    while index < len(argv):
        word = argv[index]
        if word == '--port' and index + 1 < len(argv):
            port = int(argv[index + 1]); index += 2
        elif word == '--host' and index + 1 < len(argv):
            host = argv[index + 1]; index += 2
        elif word == '--no-secure':
            secure = False; index += 1
        elif word == '--pro':
            pro = True; index += 1
        elif word == '--child':
            child = True; index += 1
        elif word in ('-h', '--help'):
            print(usage())
            return 0
        elif not word.startswith('-') and project is None:
            project = word; index += 1
        else:
            print(usage(), file=sys.stderr)
            return 2
    web = web_folder()
    if web is None and not os.environ.get('UNICORE_SERVE_WEB'):
        print('В этой сборке нет файлов окна (webui): обновите [unicore] до свежей версии.', file=sys.stderr)
        return 2
    name = ''
    if not host:
        host, name = tailnet_address()
        if not host:
            print('Tailscale на этом компьютере не найден или не включён.\n'
                  '  1. Поставьте Tailscale (tailscale.com/download) здесь и на телефоне, войдите в один аккаунт.\n'
                  '  2. Запустите снова: unicore remote\n'
                  'Без Tailscale, в своей домашней сети (не шифруется): unicore remote --host АДРЕС_ЭТОГО_КОМПЬЮТЕРА',
                  file=sys.stderr)
            return 2
    elif not is_tailnet(host) and host not in ('127.0.0.1', 'localhost'):
        print('Внимание: %s — не адрес Tailscale. В обычной сети соединение не шифруется: пользуйтесь так только дома.' % host,
              file=sys.stderr)
    project = os.path.abspath(os.path.expanduser(project)) if project else os.getcwd()
    if not os.path.isdir(project):
        print('Папка проекта не найдена: ' + project, file=sys.stderr)
        return 2
    port = _free_port(host, (PRO_PORT if pro else DEFAULT_PORT) if port is None else port)
    os.environ.update(UNICORE_SERVE_HOST=host, UNICORE_REMOTE='1', UNICORE_REMOTE_DIR=str(state_folder()),
                      UNICORE_REMOTE_NAME=name or host, UNICORE_SERVE_TOKEN=secrets.token_urlsafe(32),
                      UNICORE_FLAVOR='pro' if pro else 'unicore')
    if child:
        _leave_with_parent()
    if web is not None:
        os.environ.setdefault('UNICORE_SERVE_WEB', str(web))
    if secure:
        os.environ['UNICORE_REMOTE_SECURE'] = '1'
    try:
        return run(['chat'] + (['--ultra'] if pro else []) + ['--project', project, '--serve', str(port)])
    finally:
        withdraw('pro' if pro else 'unicore')


def command(tui, argument):
    """/remote in the terminal: how to open this computer to your phone, the paired devices, revoke."""
    words = (argument or '').split()
    devices = Devices(state_folder())
    if words[:1] == ['revoke'] and len(words) == 2:
        tui.notice('Доступ отозван.' if devices.revoke(words[1]) else 'Нет устройства с таким номером: /remote')
        return True
    items = devices.listing()
    address, name = tailnet_address()
    opened = ['%s — http://%s:%d · код %s %s' % ('unicore pro' if item['flavor'] == 'pro' else 'unicore', item['name'] or item['address'],
                                                  item['port'], item['code'][:3], item['code'][3:]) for item in running()]
    lines = ['[unicore] с телефона или другого компьютера — через Tailscale, в сессиях, файлах и моделях этого компьютера.',
             'Запуск (в отдельном окне терминала): ' + ('windows\\REMOTE.cmd' if os.name == 'nt' else 'mac/REMOTE.command' if sys.platform == 'darwin' else './linux/REMOTE.sh')
             + ' [папка проекта] — покажет адрес и код из шести цифр; на телефоне откройте адрес и введите код один раз.',
             'Tailscale здесь: ' + ((name or address) if address else 'не найден — поставьте его на этот компьютер и на телефон (tailscale.com/download)') + '.',
             'Сейчас открыт: ' + ('; '.join(opened) if opened else 'нет.'),
             'Подключённые устройства:' + ('' if items else ' пока нет.')]
    for item in items:
        lines.append('  %d · %s · было на связи %s' % (item['id'], item['name'], time.strftime('%d.%m %H:%M', time.localtime(item.get('seen') or 0))))
    if items:
        lines.append('Отозвать доступ: /remote revoke НОМЕР')
    tui.notice('\n'.join(lines))
    return True


def announce(host, name, port, code, note=''):
    """What the person at the computer sees: where to go on the phone, and the code."""
    shown = name or host
    lines = ['', '  %s remote — этот компьютер открыт вашим устройствам в Tailscale' % ('unicore pro' if os.environ.get('UNICORE_FLAVOR') == 'pro' else '[unicore]'),
             '  Адрес на телефоне:   http://%s:%d' % (shown, port)]
    if name and name != host:
        lines.append('  (или по номеру:      http://%s:%d)' % (host, port))
    lines += ['  Код подключения:     %s %s' % (code[:3], code[3:]) + ('   · ' + note if note else ''),
              '  Код на одно устройство, действует 10 минут. Устройства: unicore remote devices · Ctrl+C — закрыть доступ.', '']
    publish(os.environ.get('UNICORE_FLAVOR') or 'unicore', host, name, port, code)
    print('\n'.join(lines), file=sys.stderr, flush=True)
