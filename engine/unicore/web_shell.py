"""[unicore] for an application window (unicore pro, 2.12): the same session, agent and tools as the full-screen
terminal, driven over HTTP on 127.0.0.1 instead of a terminal.

`unicore chat --serve PORT` (UNICORE_SERVE_TOKEN in the environment) starts it. The window is the real full-screen
[unicore] (tui.FullScreenTerminal) running headless — web_tui.WebTUI — so every command and window of the terminal
works in the app: its dialogs are sent to the window as a tree of text, lists, fields and buttons (web_tui.serialize)
and the window's clicks come back to them. The desktop app (Tauri) or a browser talks to it:
- GET  /api/state                 — model, project, session, modes, busy, the pending approval
- GET  /api/events                — Server-Sent Events: every agent event (text, thoughts, steps, results, diffs),
                                    turn start/end, notices, approvals, state changes
- GET  /api/history               — the conversation of this session (for a window that opens later)
- POST /api/send {text}           — a message (queued while the agent works); POST /api/stop
- POST /api/approve {id, allow, always}
- GET  /api/sessions, POST /api/sessions/open {id}, POST /api/sessions/new
- GET  /api/projects, POST /api/projects/open {path}
- GET  /api/models, POST /api/models/use {index}, POST /api/models/key {provider, key}
- POST /api/mode {permission: default|yolo|yolo_plus|plan} · {work: single|multi|ultra}
- GET  /api/themes
Every request carries the token (header X-Unicore-Token, or ?token= for EventSource). Nothing listens beyond
127.0.0.1. The HTTP server lives for the whole process; each window of the run (another session, project or
model — cli.py restarts the shell, as for the terminal) attaches to it, and connected windows get 'shell' events.
"""
import json
import os
import queue
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

MAX_BODY = 1_000_000
HEARTBEAT = 15.0
STATIC_TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
                '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png',
                '.ico': 'image/x-icon', '.json': 'application/json', '.woff2': 'font/woff2', '.map': 'application/json'}


def _safe(value, depth=0):
    """JSON-ready copy of an event payload (paths, sets, objects → text)."""
    if depth > 64:
        return str(value)[:2000]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _safe(item, depth + 1) for key, item in list(value.items())[:400]}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_safe(item, depth + 1) for item in list(value)[:2000]]
    if isinstance(value, Path):
        return str(value)
    return str(value)[:4000]


# ------------------------------------------------------------------ the server (one per process)

_TOKEN_FILE = {'mtime': None, 'value': ''}


def _token_file():
    """UNICORE_SERVE_TOKEN_FILE: a second key, read from that file (again whenever it changes). The phone app's Linux
    starts [unicore] once when its image is made and restores that saved machine on every device, so the key fixed at
    start would be the same everywhere; the app writes a fresh one into the file instead."""
    path = os.environ.get('UNICORE_SERVE_TOKEN_FILE')
    if not path:
        return ''
    try:
        mtime = os.stat(path).st_mtime_ns
        if mtime != _TOKEN_FILE['mtime']:
            value = open(path, encoding='utf-8').read().strip()
            _TOKEN_FILE.update(mtime=mtime, value=value if len(value) >= 16 else '')
    except OSError:
        _TOKEN_FILE.update(mtime=None, value='')
    return _TOKEN_FILE['value']


def _trusted_origin(origin):
    """The app's own pages (tauri://localhost, http://tauri.localhost on Windows, the phone app) and this computer's
    loopback — by exact host, so http://localhost.example.com or http://127.0.0.1.nip.io are not let in."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(origin)
        host, scheme = (parts.hostname or '').lower(), parts.scheme
        parts.port                                    # a malformed port raises
    except ValueError:
        return False
    if scheme == 'tauri':
        return host == 'localhost'
    if scheme in ('http', 'https'):
        return host in ('tauri.localhost', 'localhost', '127.0.0.1', '::1')
    return False


class Hub:
    def __init__(self, port, token, web=None):
        self.token = token
        self.web = Path(web).resolve() if web else None
        self.clients = []
        self.lock = threading.Lock()
        self.shell = None
        self.closed = threading.Event()
        self.recent = []                       # the last events, for a window that connects mid-turn
        # `unicore remote` (remote.py): another address than 127.0.0.1, paired devices with their own keys
        self.host = os.environ.get('UNICORE_SERVE_HOST') or '127.0.0.1'
        self.remote = os.environ.get('UNICORE_REMOTE') == '1'
        self.devices = self.pairing = None
        if self.remote:
            from . import remote as _remote
            self.devices = _remote.Devices(os.environ.get('UNICORE_REMOTE_DIR') or _remote.state_folder())
            self.pairing = _remote.Pairing(lambda code, note: _remote.announce(
                self.host, os.environ.get('UNICORE_REMOTE_NAME') or '', self.port, code, note))
        self.remote_child = None               # «Удалённый доступ» switched on from this window (remote.Child)
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _authorized(self):
                given = self.headers.get('X-Unicore-Token') or parse_qs(urlsplit(self.path).query).get('token', [''])[0]
                if secrets.compare_digest(given or '', hub.token):
                    return True
                current = _token_file()                # the app's Linux: a key that changes after the VM is restored
                if current and secrets.compare_digest(given or '', current):
                    return True
                return hub.devices is not None and hub.devices.check(given or '') is not None

            def _cors(self):
                origin = self.headers.get('Origin') or ''
                if _trusted_origin(origin):
                    self.send_header('Access-Control-Allow-Origin', origin)
                    self.send_header('Vary', 'Origin')
                    self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-Unicore-Token')
                    self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

            def _reply(self, code, data):
                body = json.dumps(_safe(data), ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self._cors()
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self):
                self.send_response(204)
                self._cors()
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_GET(self):
                path = urlsplit(self.path).path
                if not path.startswith('/api/'):
                    return self._static(path)
                if path == '/api/pair':                # what a device sees before it is paired: nothing private
                    return self._reply(200, hub.pair_info(self._authorized()))
                if not self._authorized():
                    return self._reply(401, {'error': 'token'})
                if path == '/api/events':
                    return self._events()
                if path == '/api/file':                # «Скачать»: a project file as it is (attachments.py)
                    return self._file(parse_qs(urlsplit(self.path).query))
                try:
                    return self._reply(200, hub.get(path, parse_qs(urlsplit(self.path).query)))
                except KeyError:
                    return self._reply(404, {'error': 'not found'})
                except Exception as exc:  # noqa: BLE001 - one request fails, the server stays
                    return self._reply(500, {'error': str(exc)[:500] or type(exc).__name__})

            def do_POST(self):
                path = urlsplit(self.path).path
                pairing = path == '/api/pair' and hub.pairing is not None
                if not pairing and not self._authorized():
                    return self._reply(401, {'error': 'token'})
                size = int(self.headers.get('Content-Length') or 0)
                if path == '/api/attach' and not pairing:   # a file's bytes, not JSON (attachments.py)
                    return self._attach(size)
                if path == '/api/sync/import' and not pairing:   # another device's sessions (sync.py), a zip
                    return self._sync_import(size)
                if size > (2000 if pairing else MAX_BODY):
                    return self._reply(413, {'error': 'too large'})
                try:
                    data = json.loads(self.rfile.read(size).decode('utf-8') or '{}') if size else {}
                except ValueError:
                    return self._reply(400, {'error': 'json'})
                if pairing:
                    try:
                        return self._reply(200, hub.pair(data if isinstance(data, dict) else {}))
                    except ValueError as exc:
                        time.sleep(0.6)                # a wrong code costs time
                        return self._reply(403, {'error': str(exc)[:300]})
                if path == '/api/sync/bundle':         # this device's sessions for another one (sync.py)
                    shell = hub.shell
                    if shell is None:
                        return self._reply(503, {'error': '[unicore] ещё запускается'})
                    try:
                        return self._raw(shell.web_sync_bundle(data if isinstance(data, dict) else {}))
                    except Exception as exc:  # noqa: BLE001
                        return self._reply(500, {'error': str(exc)[:500] or type(exc).__name__})
                try:
                    return self._reply(200, hub.post(path, data if isinstance(data, dict) else {}))
                except KeyError:
                    return self._reply(404, {'error': 'not found'})
                except ValueError as exc:
                    return self._reply(400, {'error': str(exc)[:500]})
                except Exception as exc:  # noqa: BLE001
                    return self._reply(500, {'error': str(exc)[:500] or type(exc).__name__})

            def _sync_import(self, size):
                from . import sync
                if size <= 0 or size > sync.MAX_BUNDLE:
                    return self._reply(413, {'error': 'too large'})
                body = self.rfile.read(size)
                shell = hub.shell
                if shell is None:
                    return self._reply(503, {'error': '[unicore] ещё запускается'})
                try:
                    return self._reply(200, shell.web_sync_import(body))
                except ValueError as exc:
                    return self._reply(400, {'error': str(exc)[:500]})
                except Exception as exc:  # noqa: BLE001
                    return self._reply(500, {'error': str(exc)[:500] or type(exc).__name__})

            def _raw(self, body, kind='application/zip'):
                self.send_response(200)
                self._cors()
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def _attach(self, size):
                from . import attachments
                if size <= 0 or size > attachments.MAX_FILE:
                    self.rfile.read(min(max(size, 0), 1 << 20))
                    return self._reply(413, {'error': 'Файл больше %d МБ' % (attachments.MAX_FILE // 1024 // 1024)})
                query = parse_qs(urlsplit(self.path).query)
                body = self.rfile.read(size)
                shell = hub.shell
                if shell is None:
                    return self._reply(503, {'error': '[unicore] ещё запускается'})
                try:
                    return self._reply(200, shell.web_attach((query.get('name') or [''])[0], (query.get('batch') or [''])[0], body))
                except ValueError as exc:
                    return self._reply(400, {'error': str(exc)[:500]})
                except Exception as exc:  # noqa: BLE001
                    return self._reply(500, {'error': str(exc)[:500] or type(exc).__name__})

            def _file(self, query):
                from . import attachments
                shell = hub.shell
                try:
                    if shell is None:
                        raise ValueError('[unicore] ещё запускается')
                    body, kind, name = attachments.read(shell.project, (query.get('path') or [''])[0])
                except ValueError as exc:
                    return self._reply(404, {'error': str(exc)[:500]})
                from urllib.parse import quote
                self.send_response(200)
                self._cors()
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(body)))
                inline = (query.get('inline') or [''])[0] == '1'
                self.send_header('Content-Disposition', ('inline' if inline else 'attachment') + "; filename*=UTF-8''" + quote(name))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def _events(self):
                feed = queue.Queue(maxsize=5000)
                with hub.lock:
                    hub.clients.append(feed)
                    backlog = list(hub.recent)
                self.send_response(200)
                self._cors()
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                try:
                    self._send({'type': 'hello', 'state': hub.state(), 'backlog': len(backlog)})
                    for item in backlog:
                        self._send(item)
                    while not hub.closed.is_set():
                        try:
                            item = feed.get(timeout=HEARTBEAT)
                        except queue.Empty:
                            self.wfile.write(b': ping\n\n')
                            self.wfile.flush()
                            continue
                        self._send(item)
                except (OSError, ValueError):
                    pass
                finally:
                    with hub.lock:
                        if feed in hub.clients:
                            hub.clients.remove(feed)

            def _send(self, item):
                data = json.dumps(item, ensure_ascii=False)
                self.wfile.write(('data: ' + data + '\n\n').encode('utf-8'))
                self.wfile.flush()

            def _static(self, path):
                root = hub.web
                if root is None:
                    return self._reply(404, {'error': 'no web files'})
                target = (root / (path.lstrip('/') or 'index.html')).resolve()
                if root not in target.parents and target != root or not target.is_file():
                    target = root / 'index.html'
                try:
                    body = target.read_bytes()
                except OSError:
                    return self._reply(404, {'error': 'not found'})
                self.send_response(200)
                self.send_header('Content-Type', STATIC_TYPES.get(target.suffix, 'application/octet-stream'))
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer((self.host, int(port)), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, name='unicore-web', daemon=True)
        self.thread.start()

    # ---------------------------------------------------- events
    def broadcast(self, item):
        item = _safe(item)
        with self.lock:
            self.recent.append(item)
            if item.get('type') == 'turn' and item.get('phase') == 'start':
                self.recent = [item]          # a window that connects mid-turn gets this turn from its start
            del self.recent[:-3000]
            clients = list(self.clients)
        for feed in clients:
            try:
                feed.put_nowait(item)
            except queue.Full:
                pass

    # ---------------------------------------------------- remote devices
    def flavor(self):
        return os.environ.get('UNICORE_FLAVOR') or 'unicore'

    def pair_info(self, authorized):
        import socket
        return {'remote': self.remote, 'paired': bool(authorized), 'flavor': self.flavor(), 'version': _version(),
                'computer': os.environ.get('UNICORE_REMOTE_NAME') or socket.gethostname(), 'others': self.others()}

    def others(self):
        """The other [unicore] of this computer that is open to devices too (unicore next to unicore pro): where."""
        if not self.remote:
            return []
        from . import remote as _remote
        return [{'flavor': item['flavor'], 'port': item['port']} for item in _remote.running(codes=False) if item['flavor'] != self.flavor()]

    def beat(self):
        """A remote keeps its «running» note fresh (remote.publish) until it closes."""
        from . import remote as _remote
        while not self.closed.wait(_remote.BEAT_SECONDS):
            _remote.publish(self.flavor(), self.host, os.environ.get('UNICORE_REMOTE_NAME') or '', self.port, self.pairing.current())

    def devices_view(self):
        from . import remote as _remote
        devices = self.devices if self.devices is not None else _remote.Devices(_remote.state_folder())
        child = self.remote_child
        return {'remote': self.remote, 'devices': devices.listing(), 'code': self.pairing.current() if self.pairing is not None else '',
                'running': [] if self.remote else _remote.running(), 'own': bool(child is not None and child.alive()) and child.flavor}

    def remote_switch(self, data):
        """The window's «Удалённый доступ»: open this computer's [unicore] to the person's devices, or close it."""
        from . import remote as _remote
        if self.remote:
            raise ValueError('Удалённый доступ включают и выключают на самом компьютере.')
        if self.remote_child is None:
            self.remote_child = _remote.Child()
        if data.get('op') == 'stop':
            self.remote_child.stop()
        else:
            shell = self.shell
            project = getattr(shell, 'project', None) or os.getcwd()
            self.remote_child.start(str(project), pro=bool(data.get('pro')))
        return self.devices_view()

    def pair(self, data):
        self.pairing.take(data.get('code'))
        return {'token': self.devices.add(data.get('name')), 'flavor': self.flavor()}

    # ---------------------------------------------------- requests
    def state(self):
        shell = self.shell
        return shell.web_state() if shell is not None else dict({'attached': False}, **self.remote_state())

    def remote_state(self):
        """For a session led from another device: which [unicore] of which computer this is."""
        if not self.remote:
            return {}
        import socket
        return {'remote': {'flavor': self.flavor(), 'computer': os.environ.get('UNICORE_REMOTE_NAME') or socket.gethostname(),
                           'others': self.others()}}

    def get(self, path, query):
        shell = self.shell
        if path == '/api/state':
            return self.state()
        if path == '/api/themes':
            from .terminal_ui import THEMES
            return {'themes': [dict(value, key=key) for key, value in THEMES.items()]}
        if path == '/api/devices':
            return self.devices_view()
        if shell is None:
            raise KeyError(path)
        return shell.web_get(path, query)

    def post(self, path, data):
        if path == '/api/devices/revoke':
            from . import remote as _remote
            devices = self.devices if self.devices is not None else _remote.Devices(_remote.state_folder())
            return dict(self.devices_view(), ok=devices.revoke(data.get('id')), devices=devices.listing())
        if path == '/api/remote':
            return self.remote_switch(data)
        if path == '/api/quit':
            shell = self.shell
            if shell is not None:
                shell.web_finish(0)
            self.closed.set()
            return {'ok': True}
        shell = self.shell
        if shell is None:
            raise ValueError('[unicore] is switching windows; try again in a moment')
        return shell.web_post(path, data)

    def attach(self, shell):
        self.shell = shell
        self.broadcast({'type': 'shell', 'state': shell.web_state()})

    def detach(self, shell):
        if self.shell is shell:
            self.shell = None


_hub = None
_hub_lock = threading.Lock()


def hub(port=0, token=None, web=None):
    global _hub
    with _hub_lock:
        if _hub is None:
            _hub = Hub(port, token or os.environ.get('UNICORE_SERVE_TOKEN') or secrets.token_urlsafe(24),
                       web or os.environ.get('UNICORE_SERVE_WEB') or None)
            ready = os.environ.get('UNICORE_SERVE_READY')
            line = json.dumps({'unicore_serve': True, 'port': _hub.port})
            print(line, flush=True)                 # the app reads the port from the first line
            if _hub.remote:
                from . import remote as _remote
                _remote.announce(_hub.host, os.environ.get('UNICORE_REMOTE_NAME') or '', _hub.port, _hub.pairing.current())
                threading.Thread(target=_hub.beat, name='unicore-remote-beat', daemon=True).start()
            if ready:
                try:
                    Path(ready).write_text(line, encoding='utf-8')
                except OSError:
                    pass
        return _hub


def app_home():
    """The folder of the terminal launcher (app/launch.py user_home): the window shares its sessions and memory."""
    if os.environ.get('UNICORE_HOME'):
        return Path(os.environ['UNICORE_HOME']).expanduser().resolve()
    import sys
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'unicore'
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share') / 'unicore'


def apply_defaults(args):
    ""
    from . import keystore
    from .connections import default_config
    try:
        keystore.load_into_env('UNICORE_OPENAI_KEY')
    except Exception:  # noqa: BLE001 - a locked keychain: the window asks for a key
        pass
    home = app_home()
    if not hasattr(args, 'state_dir'):
        args.state_dir = home / 'state'
        try:
            args.state_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    if hasattr(args, 'config'):
        return
    try:
        remembered = Path((home / 'pro-profile.txt').read_text(encoding='utf-8').strip())
    except (OSError, ValueError):
        remembered = None
    for candidate in (remembered, default_config()):
        if candidate is not None and candidate.is_file() and not nvidia_profile(candidate):
            args.config = candidate
            return


def nvidia_profile(path):
    """A profile file that points at NVIDIA's endpoint (the app leaves those to the terminal)."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and 'nvidia.com' in str(data.get('base_url') or '')


def remember_profile(path):
    try:
        home = app_home()
        home.mkdir(parents=True, exist_ok=True)
        (home / 'pro-profile.txt').write_text(str(path), encoding='utf-8')
    except OSError:
        pass


def _version():
    try:
        from . import __version__
        return __version__
    except Exception:  # noqa: BLE001
        return ''
