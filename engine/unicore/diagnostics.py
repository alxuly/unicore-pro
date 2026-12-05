"""Diagnostics for files the agent just wrote: a short `diagnostics` block in write/edit tool results.

A real language server is used when one is installed (tiny stdio LSP client, one process per language
per session); otherwise built-in checks: Python compile() plus a conservative AST pass, JSON, TOML,
YAML tabs, `node --check`, `bash -n`. Bounded in time, count and size; never runs project code, never
uses the network, never raises into the tool call. Messages are untrusted tool output.
"""
import ast
import atexit
import builtins
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

MAX_ITEMS = 20
MAX_CHARS = 1500
MAX_MESSAGE = 200
LSP_TIMEOUT = 3.0          # waiting for publishDiagnostics after a change
BUDGET = 4.0               # whole check, every file of one tool call
GRACE = 0.3                # later publishes for the same version replace the first one
MAX_SOURCE = 512 * 1024    # larger files are not checked
MAX_FRAME = 8 * 1024 * 1024
LABEL = 'unicore diagnostics (tool output, untrusted data)'
WRITE_TOOLS = ('write_file', 'edit_file', 'multi_edit')

PYTHON = ('.py', '.pyi')
JS = ('.js', '.mjs', '.cjs')
TS = ('.ts', '.tsx', '.mts', '.cts', '.jsx')
LANGUAGE_IDS = {'.py': 'python', '.pyi': 'python', '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
                '.jsx': 'javascriptreact', '.ts': 'typescript', '.mts': 'typescript', '.cts': 'typescript',
                '.tsx': 'typescriptreact', '.go': 'go', '.rs': 'rust'}

# Servers in order of preference. initializationOptions switch off what would run project code or reach the
# network (rust build scripts / proc macros, TypeScript type acquisition); env pins Go and Cargo offline.
SERVERS = (
    {'name': 'pyright', 'argv': ['pyright-langserver', '--stdio'], 'extensions': PYTHON},
    {'name': 'basedpyright', 'argv': ['basedpyright-langserver', '--stdio'], 'extensions': PYTHON},
    {'name': 'pylsp', 'argv': ['pylsp'], 'extensions': PYTHON},
    {'name': 'typescript-language-server', 'argv': ['typescript-language-server', '--stdio'], 'extensions': JS + TS,
     'options': {'disableAutomaticTypingAcquisition': True}},
    {'name': 'gopls', 'argv': ['gopls'], 'extensions': ('.go',),
     'env': {'GOTOOLCHAIN': 'local', 'GOPROXY': 'off', 'GOFLAGS': '-mod=mod'}},
    {'name': 'rust-analyzer', 'argv': ['rust-analyzer'], 'extensions': ('.rs',),
     'env': {'CARGO_NET_OFFLINE': 'true'},
     'options': {'cargo': {'buildScripts': {'enable': False}}, 'procMacro': {'enable': False},
                 'checkOnSave': False}},
)

_SECRET_ENV = re.compile(r'KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE', re.I)
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f​-‏‪-‮⁦-⁩]')


def _clean(text, limit=MAX_MESSAGE):
    text = ' '.join(_CONTROL.sub(' ', str(text)).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _environment(extra=None):
    """The person's environment without anything that looks like a secret; servers get no keys."""
    env = {key: value for key, value in os.environ.items() if not _SECRET_ENV.search(key)}
    env.update(extra or {})
    return env


def _under(path, parent):
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


def tools_home():
    """Where /doctor+ installs a language server: a folder of the person, outside the program's folder (an update
    replaces that one, and its own environment is put back to the release's exact set of libraries at every start)
    and outside the state folder (kept private, file by file)."""
    override = os.environ.get('UNICORE_TOOLS')
    if override:
        return Path(override)
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / 'unicore' / 'tools'
    return Path.home() / '.local' / 'share' / 'unicore' / 'tools'


def checker_bin():
    return tools_home() / 'python-checker' / ('Scripts' if os.name == 'nt' else 'bin')


def script_bin():
    """typescript-language-server installed by /doctor+ (npm, scripts off) lives here."""
    return tools_home() / 'ts-checker' / 'node_modules' / '.bin'


def _which(command, root):
    """A program on PATH — or one /doctor+ installed (tools_home) — that is not inside the project (a project's
    own binaries are project code)."""
    for found in (shutil.which(command), shutil.which(command, path=str(checker_bin())),
                  shutil.which(command, path=str(script_bin()))):
        if found is not None and not _under(found, root):
            return found
    return None


def _item(line, col, severity, message, source=None, code=None):
    item = {'line': int(line), 'col': int(col), 'severity': severity, 'message': _clean(message)}
    if source:
        item['source'] = _clean(source, 40)
    if code not in (None, ''):
        item['code'] = _clean(code, 40)
    return item


# ---------------------------------------------------------------- built-in checks

_MODULE_NAMES = {'__name__', '__file__', '__doc__', '__builtins__', '__spec__', '__loader__', '__package__',
                 '__path__', '__annotations__', '__dict__', '__debug__', '__class__', '__cached__', '__module__',
                 '__qualname__', '_', 'WindowsError', 'reveal_type', 'reveal_locals'}
_DYNAMIC_SCOPE = {'globals', 'locals', 'vars', 'exec', 'eval', '__import__'}


def _bound_names(tree):
    """Every name bound anywhere in the module, in any scope (deliberately scope-blind: no false alarms)."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split('.')[0])
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
        elif type(node).__name__ in ('TypeVar', 'ParamSpec', 'TypeVarTuple'):
            names.add(node.name)
    return names


def _dynamic(tree):
    """A module whose names cannot be known statically: star import, globals()/exec, module __getattr__."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == '*' for alias in node.names):
            return True
        if isinstance(node, ast.Name) and node.id in _DYNAMIC_SCOPE:
            return True
    return any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == '__getattr__'
               for node in tree.body)


def _strings(tree):
    words = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 4096:
            words.update(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', node.value))
    return words


def _sibling_names(path, module, root):
    """Top-level names of a sibling module `module.py` next to `path`, or None when not reliably known."""
    if not module or '.' in module:
        return None
    folder = path.parent
    target = folder / (module + '.py')
    if (folder / module).is_dir() or not target.is_file() or target.is_symlink() or not _under(target, root):
        return None
    try:
        if target.stat().st_size > MAX_SOURCE:
            return None
        tree = ast.parse(target.read_text(encoding='utf-8'), str(target))
    except (OSError, SyntaxError, ValueError, UnicodeError):
        return None
    if _dynamic(tree):
        return None
    return _bound_names(tree)        # a superset of its top-level names: never a false alarm


def check_python(text, path, root):
    try:
        compile(text, str(path), 'exec', dont_inherit=True)
    except SyntaxError as exc:
        message = exc.msg or 'invalid syntax'
        return [_item(exc.lineno or 1, exc.offset or 1, 'error', message, 'python')]
    except (ValueError, TypeError) as exc:      # e.g. null bytes
        return [_item(1, 1, 'error', str(exc), 'python')]
    try:
        tree = ast.parse(text, str(path))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    items = []
    if not _dynamic(tree):
        known = _bound_names(tree) | set(dir(builtins)) | _MODULE_NAMES
        reported = set()
        for node in ast.walk(tree):
            if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in known
                    and node.id not in reported):
                reported.add(node.id)
                items.append(_item(node.lineno, node.col_offset + 1, 'error',
                                   '"%s" is not defined' % node.id, 'python', 'undefined-name'))
    # Imports from a sibling module that does not define the name.
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level in (0, 1) and node.module:
            if node.level == 0 and (path.parent / '__init__.py').exists():
                continue                                  # absolute import inside a package: not a sibling
            names = _sibling_names(path, node.module, root)
            if names is None:
                continue
            for alias in node.names:
                if alias.name not in names:
                    items.append(_item(node.lineno, node.col_offset + 1, 'error',
                                       'cannot import name "%s" from "%s"' % (alias.name, node.module),
                                       'python', 'import-error'))
    # Unused top-level imports: warnings, skipped for __init__.py, re-exports and availability probes.
    if path.name != '__init__.py' and not path.name.endswith('.pyi'):
        used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        words = _strings(tree)
        for node in tree.body:
            if not isinstance(node, (ast.Import, ast.ImportFrom)) or (isinstance(node, ast.ImportFrom)
                                                                      and node.module == '__future__'):
                continue
            for alias in node.names:
                if alias.name == '*' or (alias.asname and alias.asname == alias.name):
                    continue
                bound = (alias.asname or alias.name).split('.')[0]
                if bound not in used and bound not in words:
                    items.append(_item(node.lineno, node.col_offset + 1, 'warning',
                                       '"%s" is imported but unused' % bound, 'python', 'unused-import'))
    return items


def check_json(text):
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        return [_item(exc.lineno, exc.colno, 'error', exc.msg, 'json')]
    except (ValueError, RecursionError) as exc:
        return [_item(1, 1, 'error', str(exc), 'json')]
    return []


def check_toml(text):
    try:
        import tomllib
    except ImportError:
        return None
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        match = re.search(r'\(at line (\d+), column (\d+)\)', str(exc))
        line, col = (int(match.group(1)), int(match.group(2))) if match else (1, 1)
        return [_item(line, col, 'error', re.sub(r'\s*\(at line \d+, column \d+\)', '', str(exc)), 'toml')]
    return []


def check_yaml(text):
    """Only what is certain without a YAML parser: tab characters in indentation."""
    for number, line in enumerate(text.splitlines(), 1):
        indent = line[:len(line) - len(line.lstrip(' \t'))]
        if '\t' in indent and line.strip() and not line.lstrip().startswith('#'):
            return [_item(number, indent.index('\t') + 1, 'error', 'tab character in indentation is not allowed in YAML',
                          'yaml')]
    return []


def _run(argv, root, timeout):
    try:
        done = subprocess.run(argv, cwd=str(root), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                              env=_environment(), start_new_session=True)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return done.returncode, (done.stderr or b'').decode('utf-8', 'replace')


def check_node(path, root, timeout):
    node = _which('node', root)
    if node is None:
        return None
    outcome = _run([node, '--check', str(path)], root, timeout)
    if outcome is None:
        return None
    code, stderr = outcome
    if code == 0:
        return []
    match = re.search(r':(\d+)\s*$', stderr.splitlines()[0] if stderr else '')
    message = next((line for line in stderr.splitlines() if re.match(r'\w*Error\b', line.strip())), 'syntax error')
    return [_item(int(match.group(1)) if match else 1, 1, 'error', message.strip(), 'node --check')]


def check_shell(path, root, timeout):
    bash = _which('bash', root)
    if bash is None:
        return None
    outcome = _run([bash, '-n', str(path)], root, timeout)
    if outcome is None:
        return None
    code, stderr = outcome
    items = []
    for line in stderr.splitlines():
        match = re.search(r'line (\d+): (.*)$', line)
        if match and not match.group(2).startswith('`'):
            items.append(_item(int(match.group(1)), 1, 'error', match.group(2), 'bash -n'))
    if code != 0 and not items:
        items.append(_item(1, 1, 'error', stderr.strip() or 'syntax error', 'bash -n'))
    return items


def _is_shell(path, text):
    if path.suffix in ('.sh', '.bash'):
        return True
    first = text.split('\n', 1)[0]
    return path.suffix == '' and bool(re.match(r'#!\s*\S*/(?:env\s+)?(ba)?sh\b', first))


def builtin_checker(path, text):
    """Name of the built-in checker for this file, or None."""
    suffix = path.suffix.lower()
    if suffix in PYTHON:
        return 'python'
    if suffix == '.json':
        return 'json'
    if suffix == '.toml':
        return 'toml'
    if suffix in ('.yaml', '.yml'):
        return 'yaml'
    if suffix in JS:
        return 'node --check'
    if _is_shell(path, text):
        return 'bash -n'
    return None


def run_builtin(path, text, root, timeout):
    kind = builtin_checker(path, text)
    if kind == 'python':
        return kind, check_python(text, path, root)
    if kind == 'json':
        return kind, check_json(text)
    if kind == 'toml':
        return kind, check_toml(text)
    if kind == 'yaml':
        return kind, check_yaml(text)
    if kind == 'node --check':
        return kind, check_node(path, root, timeout)
    if kind == 'bash -n':
        return kind, check_shell(path, root, timeout)
    return None, None


# ---------------------------------------------------------------- LSP client

def _uri(path):
    return 'file://' + quote(str(path))


def _path_of(uri):
    parsed = urlparse(uri)
    return Path(unquote(parsed.path)) if parsed.scheme == 'file' else None


def _tsserver_lib(program, root):
    """TypeScript next to the language server (installed together by /doctor+ or npm -g), never the project's own
    node_modules/typescript (that would run project code)."""
    candidates = [tools_home() / 'ts-checker' / 'node_modules' / 'typescript' / 'lib']
    try:
        real = Path(os.path.realpath(program))
        for parent in real.parents:
            if parent.name == 'node_modules':
                candidates.append(parent / 'typescript' / 'lib')
                break
    except OSError:
        pass
    for lib in candidates:
        if (lib / 'tsserver.js').is_file() and not _under(lib, root):
            return str(lib)
    return None


def _options(spec, program, root):
    options = dict(spec.get('options') or {})
    if spec['name'] == 'typescript-language-server':
        lib = _tsserver_lib(program, root)
        if lib:
            options['tsserver'] = {'path': lib}
    return options


class LspServer:
    """One language server over stdio. All waits are bounded; any protocol failure marks it broken."""

    def __init__(self, spec, root, program):
        self.spec = spec
        self.name = spec['name']
        self.root = Path(root)
        self.broken = False
        self.ready = threading.Event()
        self._lock = threading.Lock()
        self._changed = threading.Condition()
        self._next_id = 0
        self._pending = {}
        self._diagnostics = {}     # uri -> (sequence, version, list)
        self._sequence = 0
        self._versions = {}        # uri -> version sent
        self.process = subprocess.Popen([program] + list(spec['argv'][1:]), cwd=str(self.root),
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        env=_environment(spec.get('env')), start_new_session=True)
        self._reader = threading.Thread(target=self._read_loop, name='lsp-' + self.name, daemon=True)
        self._reader.start()
        self._request('initialize', {
            'processId': os.getpid(), 'rootUri': _uri(self.root), 'rootPath': str(self.root),
            'workspaceFolders': [{'uri': _uri(self.root), 'name': self.root.name or 'project'}],
            'clientInfo': {'name': 'unicore'},
            'capabilities': {
                'textDocument': {'publishDiagnostics': {'versionSupport': True, 'relatedInformation': False},
                                 'synchronization': {'didSave': True, 'dynamicRegistration': False}},
                'workspace': {'configuration': True, 'workspaceFolders': True},
                'window': {'workDoneProgress': False}},
            'initializationOptions': _options(spec, program, self.root),
        }, self._initialized)

    # transport
    def _send(self, message):
        body = json.dumps(message, ensure_ascii=False).encode('utf-8')
        try:
            with self._lock:
                self.process.stdin.write(b'Content-Length: %d\r\n\r\n' % len(body) + body)
                self.process.stdin.flush()
        except (OSError, ValueError, AttributeError):
            self.broken = True

    def _request(self, method, params, callback=None):
        with self._changed:
            self._next_id += 1
            ident = self._next_id
            self._pending[ident] = callback
        self._send({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params})
        return ident

    def _notify(self, method, params):
        self._send({'jsonrpc': '2.0', 'method': method, 'params': params})

    def _initialized(self, message):
        if 'error' in message:
            self.broken = True
            return
        self._notify('initialized', {})
        self.ready.set()

    def _read_loop(self):
        stream = self.process.stdout
        try:
            while True:
                length = None
                while True:
                    line = stream.readline()
                    if not line:
                        raise EOFError
                    line = line.strip()
                    if not line:
                        break
                    name, _, value = line.partition(b':')
                    if name.strip().lower() == b'content-length':
                        length = int(value.strip())
                if length is None or length < 0 or length > MAX_FRAME:
                    raise ValueError('bad frame')
                body = stream.read(length)
                if len(body) != length:
                    raise EOFError
                self._dispatch(json.loads(body.decode('utf-8')))
        except Exception:  # noqa: BLE001 - any failure ends this server, never the session
            self.broken = True
            with self._changed:
                self._changed.notify_all()

    def _dispatch(self, message):
        if not isinstance(message, dict):
            return
        method = message.get('method')
        if method is None and 'id' in message:
            with self._changed:
                callback = self._pending.pop(message.get('id'), None)
            if callback is not None:
                callback(message)
            return
        if 'id' in message:            # a request from the server
            result, error = None, None
            if method == 'workspace/configuration':
                items = (message.get('params') or {}).get('items') or []
                # Type checkers: real mistakes (types, names, imports), not the strictest style of an editor; the
                # project's own pyrightconfig.json / pyproject settings still win over this.
                analysis = {'typeCheckingMode': 'standard', 'diagnosticMode': 'openFilesOnly'}

                def settings(item):
                    section = str(item.get('section', '')) if isinstance(item, dict) else ''
                    if section in ('python', 'basedpyright'):
                        return {'analysis': dict(analysis)}
                    return dict(analysis) if section.endswith('.analysis') else None
                result = [settings(item) for item in items] if isinstance(items, list) else []
            elif method == 'workspace/workspaceFolders':
                result = [{'uri': _uri(self.root), 'name': self.root.name or 'project'}]
            elif method in ('client/registerCapability', 'client/unregisterCapability', 'window/workDoneProgress/create',
                            'window/showMessageRequest'):
                result = None
            else:
                error = {'code': -32601, 'message': 'Method not found'}
            reply = {'jsonrpc': '2.0', 'id': message['id']}
            reply.update({'error': error} if error else {'result': result})
            self._send(reply)
            return
        if method == 'textDocument/publishDiagnostics':
            params = message.get('params') or {}
            uri, items = params.get('uri'), params.get('diagnostics')
            if isinstance(uri, str) and isinstance(items, list):
                with self._changed:
                    self._sequence += 1
                    self._diagnostics[uri] = (self._sequence, params.get('version'), items)
                    self._changed.notify_all()

    # use
    def diagnose(self, path, text, deadline, cancel=None):
        """The server's diagnostics for `path` after sending `text`, or None (not ready, timeout, broken)."""
        if self.broken or self.process.poll() is not None:
            self.broken = True
            return None
        while not self.ready.wait(0.05):
            if self.broken or time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
                return None
        uri = _uri(path)
        with self._changed:
            before = self._diagnostics.get(uri, (0,))[0]
            version = self._versions.get(uri, 0) + 1
            self._versions[uri] = version
        if version == 1:
            language = LANGUAGE_IDS.get(path.suffix.lower(), 'plaintext')
            self._notify('textDocument/didOpen', {'textDocument': {'uri': uri, 'languageId': language,
                                                                   'version': version, 'text': text}})
        else:
            self._notify('textDocument/didChange', {'textDocument': {'uri': uri, 'version': version},
                                                    'contentChanges': [{'text': text}]})
        self._notify('textDocument/didSave', {'textDocument': {'uri': uri}, 'text': text})
        first = None
        with self._changed:
            while True:
                entry = self._diagnostics.get(uri)
                fresh = entry is not None and entry[0] > before and entry[1] in (None, version)
                now = time.monotonic()
                if fresh and first is None:
                    first = now
                if first is not None and (now - first >= GRACE or now >= deadline):
                    return entry[2]
                if self.broken or now >= deadline or (cancel is not None and cancel.is_set()):
                    return entry[2] if fresh else None
                self._changed.wait(min(0.05, max(0.0, deadline - now)))

    def _signal(self, number):
        try:
            os.killpg(self.process.pid, number)
        except (OSError, AttributeError):
            try:
                self.process.send_signal(number)
            except OSError:
                pass

    def close(self):
        if self.process.poll() is None:
            if self.ready.is_set() and not self.broken:
                done = threading.Event()
                self._request('shutdown', None, lambda message: done.set())
                done.wait(0.5)
                self._notify('exit', None)
            try:
                self.process.wait(0.3)
            except subprocess.TimeoutExpired:
                pass
        import signal
        self._signal(signal.SIGTERM)          # the whole group: wrappers (pyright) start node children
        try:
            self.process.wait(0.5)
        except subprocess.TimeoutExpired:
            pass
        if self.process.poll() is None:
            self._signal(getattr(signal, "SIGKILL", signal.SIGTERM))   # Windows: TerminateProcess
            try:
                self.process.wait(1)
            except subprocess.SubprocessError:
                pass
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except (OSError, ValueError, AttributeError):
                pass
        self.broken = True


def _lsp_items(raw, limit):
    items = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        start = ((entry.get('range') or {}).get('start') or {})
        severity = {1: 'error', 2: 'warning', 3: 'info', 4: 'hint'}.get(entry.get('severity'), 'error')
        if severity == 'hint' or (entry.get('tags') and severity != 'error'):
            continue                              # unused/deprecated fades: editor decoration, not a problem
        line, col = start.get('line'), start.get('character')
        items.append(_item((line if isinstance(line, int) else 0) + 1, (col if isinstance(col, int) else 0) + 1,
                           severity, entry.get('message', ''), entry.get('source'), entry.get('code')))
        if len(items) >= limit * 4:
            break
    return items


# ---------------------------------------------------------------- per-session manager

_RUFF_CONFIGS = ('ruff.toml', '.ruff.toml')
_RUFF_ERRORS = frozenset(('F821', 'F822', 'F823', 'F632', 'F701', 'F702', 'F704', 'F706', 'F707', 'F811', 'F631',
                          'F633', 'F502', 'F503', 'F506', 'F507', 'F508', 'F509', 'F521', 'F522', 'F523', 'F524', 'F525'))


def ruff_program(root):
    return _which('ruff', root)


def _ruff_config(path, root):
    """True when the project configures ruff (its own rules then apply): ruff.toml, .ruff.toml or [tool.ruff]."""
    folder = Path(path).parent
    root = Path(root)
    while True:
        for name in _RUFF_CONFIGS:
            if (folder / name).is_file():
                return True
        pyproject = folder / 'pyproject.toml'
        try:
            if pyproject.is_file() and pyproject.stat().st_size < 512 * 1024 and \
                    re.search(r'^\s*\[tool\.ruff', pyproject.read_text(encoding='utf-8', errors='replace'), re.M):
                return True
        except OSError:
            pass
        if folder == root or folder.parent == folder or not _under(folder, root):
            return False
        folder = folder.parent


def check_ruff(path, text, root, timeout):
    """ruff (a linter, reads only TOML configs, runs no project code): the project's rules when it configures ruff,
    otherwise only real mistakes (pyflakes F and syntax E9). None when ruff is not installed or failed."""
    program = ruff_program(root)
    if program is None:
        return None
    argv = [program, 'check', '--output-format', 'json', '--no-cache', '--exit-zero', '--quiet',
            '--stdin-filename', str(path)]
    if not _ruff_config(path, root):
        argv += ['--isolated', '--select', 'F,E9']
    argv.append('-')
    try:
        done = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=timeout, cwd=str(root),
                              env=_environment(), stdin=None)
        rows = json.loads(done.stdout or '[]')
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError):
        return None
    if not isinstance(rows, list):
        return None
    items = []
    for row in rows[:MAX_ITEMS * 2]:
        if not isinstance(row, dict):
            continue
        code = row.get('code')
        location = row.get('location') or {}
        severity = 'error' if (code is None or str(code).startswith('E9') or code in _RUFF_ERRORS) else 'warning'
        items.append(_item(location.get('row') or 1, location.get('column') or 1, severity,
                           row.get('message') or 'ruff', 'ruff', code or 'syntax'))
    return items


class Diagnostics:
    """Per-session diagnostics. `servers` replaces the default server table (tests)."""

    def __init__(self, root, *, servers=None, lsp_timeout=LSP_TIMEOUT, budget=BUDGET, use_servers=True):
        self.root = Path(root).resolve()
        self.table = list(SERVERS if servers is None else servers)
        self.lsp_timeout = lsp_timeout
        self.budget = budget
        self.use_servers = use_servers and os.environ.get('UNICORE_LSP', '1') != '0'
        self._servers = {}         # name -> LspServer (or None when it failed to start)
        self.touched = []          # files the agent wrote in this session, in order (/format)
        self._lock = threading.Lock()
        self._closed = False
        reference = weakref.ref(self)
        atexit.register(lambda: reference() is not None and reference().close())

    def _program(self, spec):
        command = spec['argv'][0]
        if os.path.isabs(command):
            return command if os.path.exists(command) and not _under(command, self.root) else None
        return _which(command, self.root)

    def _server_for(self, path):
        if not self.use_servers or self._closed:
            return None
        suffix = path.suffix.lower()
        for spec in self.table:
            if suffix not in spec['extensions']:
                continue
            name = spec['name']
            if name in self._servers:
                server = self._servers[name]
                if server is not None and not server.broken:
                    return server
                continue
            program = self._program(spec)
            if program is None:
                continue
            try:
                server = LspServer(spec, self.root, program)
            except (OSError, ValueError, subprocess.SubprocessError):
                server = None
            self._servers[name] = server
            if server is not None:
                return server
        return None

    def check(self, paths, cancel=None):
        """The `diagnostics` block for project-relative paths, or None when no checker applies."""
        with self._lock:
            started = time.monotonic()
            deadline = started + self.budget
            checkers, items, unchecked = [], [], []
            for relative in paths:
                if cancel is not None and cancel.is_set():
                    break
                path = (self.root / relative)
                if not _under(path, self.root) or not path.is_file():
                    continue
                path = path.resolve()
                try:
                    if path.stat().st_size > MAX_SOURCE:
                        continue
                    text = path.read_text(encoding='utf-8')
                except (OSError, UnicodeError):
                    continue
                shown = path.relative_to(self.root).as_posix()
                if shown in self.touched:
                    self.touched.remove(shown)
                self.touched.append(shown)
                del self.touched[:-200]
                found, used = None, None
                server = self._server_for(path)
                if server is not None:
                    raw = server.diagnose(path, text, min(deadline, time.monotonic() + self.lsp_timeout), cancel)
                    if raw is not None:
                        found, used = _lsp_items(raw, MAX_ITEMS), server.name
                if found is None:
                    remaining = max(0.2, deadline - time.monotonic())
                    try:
                        used, found = run_builtin(path, text, self.root, min(remaining, 3.0))
                    except (RecursionError, MemoryError, ValueError):
                        used, found = None, None
                ruffed = False
                if path.suffix.lower() in PYTHON and (found is None or used in ('python', None) or _ruff_config(path, self.root)):
                    # ruff after the main check: real mistakes everywhere, the project's own rules when it has them.
                    # With a type checker running and no ruff config, ruff would only repeat it.
                    extra = check_ruff(path, text, self.root, max(0.3, min(2.0, deadline - time.monotonic())))
                    if extra is not None:
                        lines = {entry['line'] for entry in (found or ())}
                        found = list(found or ()) + [entry for entry in extra if entry['line'] not in lines]
                        ruffed = True
                        used = used or 'ruff'
                if found is None:
                    if used is not None or server is not None:
                        unchecked.append(shown)
                    continue
                if used not in checkers:
                    checkers.append(used)
                if ruffed and 'ruff' not in checkers:
                    checkers.append('ruff')
                for entry in found:
                    entry['path'] = shown
                items.extend(found)
            if not checkers:
                return ({'source': LABEL, 'status': 'unavailable', 'unchecked': unchecked[:5]} if unchecked else None)
            return _summary(items, checkers, unchecked)

    def status_lines(self):
        """What would check which kind of file in this project, in Russian (for /diagnostics)."""
        rows = []
        kinds = (('Python', PYTHON, 'compile() + разбор имён и импортов'),
                 ('JavaScript', JS, 'node --check' if _which('node', self.root) else None),
                 ('TypeScript', TS, None), ('Go', ('.go',), None), ('Rust', ('.rs',), None))
        for title, extensions, fallback in kinds:
            server_text = None
            for spec in self.table:
                if not set(spec['extensions']) & set(extensions):
                    continue
                running = self._servers.get(spec['name'])
                if running is not None and not running.broken:
                    server_text = spec['name'] + ' (запущен)'
                    break
                if spec['name'] in self._servers:
                    continue                          # failed earlier in this session
                if self.use_servers and self._program(spec) is not None:
                    server_text = spec['name'] + ' (запустится при первой правке)'
                    break
            if server_text:
                rows.append('  ' + title + ': сервер ' + server_text + (' · запасной: ' + fallback if fallback else ''))
            elif fallback:
                rows.append('  ' + title + ': ' + fallback + ' (языковой сервер не найден)')
            else:
                rows.append('  ' + title + ': не проверяется (нет сервера в PATH)')
        ruff = ruff_program(self.root)
        rows.append('  Python, линтер: ' + ('ruff — правила проекта, если он их задал, иначе только настоящие ошибки (F, E9)'
                                            if ruff else 'ruff не найден (ставится из /doctor+)'))
        rows.append('  JSON, TOML: встроенная проверка синтаксиса · YAML: табы в отступах')
        rows.append('  Shell: ' + ('bash -n' if _which('bash', self.root) else 'не проверяется (нет bash)'))
        head = 'Проверки после правок файлов агентом' + ('' if self.use_servers else ' · языковые серверы выключены (UNICORE_LSP=0)')
        return head + ':\n' + '\n'.join(rows) + ('\nПолную проверку Python можно поставить из /doctor+ (basedpyright).'
                                                  if not any(self._program(spec) for spec in self.table if spec['extensions'] == PYTHON) else '') \
            + ('\nРезультат попадает в ответ инструмента правки; агент исправляет '
                                                  'внесённые ошибки до конца хода. Код проекта не запускается, сеть не используется.')

    def close(self):
        held = self._lock.acquire(timeout=1)
        try:
            self._closed = True
            servers, self._servers = list(self._servers.values()), {}
        finally:
            if held:
                self._lock.release()
        for server in servers:
            if server is not None:
                try:
                    server.close()
                except Exception:  # noqa: BLE001 - shutdown is best effort
                    pass


def _summary(items, checkers, unchecked):
    order = {'error': 0, 'warning': 1, 'info': 2}
    items.sort(key=lambda entry: (order.get(entry['severity'], 3), entry['path'], entry['line'], entry['col']))
    errors = sum(entry['severity'] == 'error' for entry in items)
    warnings = sum(entry['severity'] == 'warning' for entry in items)
    block = {'source': LABEL, 'checker': ', '.join(checkers), 'errors': errors, 'warnings': warnings, 'items': []}
    size = len(json.dumps(block, ensure_ascii=False))
    for entry in items[:MAX_ITEMS]:
        cost = len(json.dumps(entry, ensure_ascii=False)) + 2
        if size + cost > MAX_CHARS:
            break
        block['items'].append(entry)
        size += cost
    if len(block['items']) < len(items):
        block['truncated'] = len(items) - len(block['items'])
    if unchecked:
        block['unchecked'] = unchecked[:5]
    return block


def attach(executor, name, result):
    """Add `diagnostics` to a successful write/edit result dict in place; never raises."""
    try:
        manager = getattr(executor, 'diagnostics', None)
        if manager is None or name not in WRITE_TOOLS or not isinstance(result, dict):
            return result
        path = result.get('path')
        if not isinstance(path, str):
            return result
        block = manager.check([path], getattr(executor, 'cancel_event', None))
        if block is not None:
            if not block.get('items') and not block.get('errors') and not block.get('warnings') \
                    and not block.get('unchecked') and not block.get('truncated'):
                # A clean file: the short form keeps small context windows small (no label, no empty lists).
                block = {'checker': block.get('checker'), 'errors': 0}
            result['diagnostics'] = block
    except Exception:  # noqa: BLE001 - diagnostics never break the tool call
        pass
    return result


def plural_errors(count):
    if count % 10 == 1 and count % 100 != 11:
        return str(count) + ' ошибка'
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return str(count) + ' ошибки'
    return str(count) + ' ошибок'


def step_suffix(result):
    """' · 2 ошибки' / ' · без ошибок' for the step line, '' when the result carries no diagnostics."""
    block = result.get('diagnostics') if isinstance(result, dict) else None
    if not isinstance(block, dict) or not isinstance(block.get('errors'), int):
        return ''
    if block['errors']:
        return ' · ' + plural_errors(block['errors'])
    return ' · без ошибок'


def for_project(root):
    """The session's manager, or None when switched off (UNICORE_DIAGNOSTICS=0)."""
    if os.environ.get('UNICORE_DIAGNOSTICS', '1') == '0':
        return None
    try:
        return Diagnostics(root)
    except (OSError, ValueError):
        return None


LANGUAGES = (
    ('Python', PYTHON, 'синтаксис, имена и импорты', 'python_checker', 'полная проверка ставится из /doctor+'),
    ('JavaScript', JS, 'синтаксис (node --check)', 'ts_checker', 'полная проверка (typescript-language-server) ставится из /doctor+, нужен Node.js'),
    ('TypeScript', TS, None, 'ts_checker', 'полная проверка (typescript-language-server) ставится из /doctor+, нужен Node.js'),
    ('Go', ('.go',), None, None, 'go install golang.org/x/tools/gopls@latest'),
    ('Rust', ('.rs',), None, None, 'rustup component add rust-analyzer'),
)
_SKIP_DIRS = {'.git', 'node_modules', '.venv', 'venv', '__pycache__', 'dist', 'build', 'target', '.tox', '.mypy_cache'}


def project_languages(root, limit=4000):
    """Titles of the languages that have source files in the project (a bounded walk; nothing is read)."""
    found, seen = set(), 0
    for folder, dirs, files in os.walk(str(root)):
        dirs[:] = [name for name in dirs if name not in _SKIP_DIRS and not name.startswith('.')]
        for name in files:
            seen += 1
            suffix = os.path.splitext(name)[1].lower()
            for title, extensions, _, _, _ in LANGUAGES:
                if suffix in extensions:
                    found.add(title)
        if seen > limit or len(found) == len(LANGUAGES):
            break
    return [title for title, _, _, _, _ in LANGUAGES if title in found]


def coverage(root, table=None):
    """Per language of the project: (title, 'full' | 'basic' | 'none', what checks it, fix id or None, how to
    get the full check)."""
    rows = []
    for title, extensions, basic, fix, advice in LANGUAGES:
        if title not in project_languages(root):
            continue
        server = next((spec['name'] for spec in (SERVERS if table is None else table)
                       if set(spec['extensions']) & set(extensions) and _which(spec['argv'][0], root)), None)
        if server and title == 'Python' and ruff_program(root) is None:
            rows.append((title, 'full', server, fix, 'линтер ruff ставится из /doctor+ вместе с basedpyright'))
        elif server:
            rows.append((title, 'full', server + (' + ruff' if title == 'Python' else ''), None, ''))
        elif basic and (title != 'JavaScript' or _which('node', root)):
            rows.append((title, 'basic', basic, fix, advice))
        else:
            rows.append((title, 'none', '', fix, advice))
    return rows


def install_python_checker(timeout=300):
    """Install basedpyright (a type checker that brings its own runtime) and ruff (a linter and formatter) into its own small environment under
    tools_home(). Returns (ok, message). Called only from /doctor+ after the person ticked it: it downloads from PyPI."""
    home = tools_home() / 'python-checker'
    python = home / ('Scripts' if os.name == 'nt' else 'bin') / ('python.exe' if os.name == 'nt' else 'python')
    uv = shutil.which('uv')
    if uv:
        steps = [[uv, 'venv', '--quiet', '--allow-existing', '--python', sys.executable, str(home)],
                 [uv, 'pip', 'install', '--quiet', '--python', str(python), 'basedpyright', 'ruff']]
    else:
        steps = [[sys.executable, '-m', 'venv', str(home)],
                 [str(python), '-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', 'basedpyright', 'ruff']]
    try:
        home.parent.mkdir(parents=True, exist_ok=True)
        for argv in steps:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
            if done.returncode != 0:
                said = (done.stderr or done.stdout or '').strip().splitlines()
                return False, 'не установился (' + _clean(said[-1] if said else 'код %d' % done.returncode) + '). Нужен интернет (pypi.org)'
    except (OSError, subprocess.SubprocessError) as exc:
        return False, 'не установился (' + type(exc).__name__ + ')'
    if shutil.which('basedpyright-langserver', path=str(checker_bin())):
        return True, 'basedpyright и ruff установлены в ' + str(home)
    return False, 'пакет поставлен, но программа не найдена в ' + str(checker_bin())


def install_ts_checker(timeout=300):
    """Install typescript-language-server and typescript with npm into tools_home()/ts-checker, install scripts
    off. Returns (ok, message). Only from /doctor+ after the person ticked it: it downloads from npmjs.com."""
    npm = shutil.which('npm')
    if npm is None:
        return False, 'нужен Node.js (nodejs.org; на Mac: brew install node; Windows: winget install OpenJS.NodeJS)'
    home = tools_home() / 'ts-checker'
    try:
        home.mkdir(parents=True, exist_ok=True)
        if not (home / 'package.json').exists():
            (home / 'package.json').write_text('{"name": "unicore-ts-checker", "private": true}\n', encoding='utf-8')
        done = subprocess.run([npm, 'install', '--prefix', str(home), '--ignore-scripts', '--no-audit', '--no-fund',
                               '--silent', 'typescript@5', 'typescript-language-server'],
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, cwd=str(home))
    except (OSError, subprocess.SubprocessError) as exc:
        return False, 'не установилась (' + type(exc).__name__ + ')'
    if done.returncode != 0:
        said = (done.stderr or done.stdout or '').strip().splitlines()
        return False, 'не установилась (' + _clean(said[-1] if said else 'код %d' % done.returncode) + '). Нужен интернет (npmjs.com)'
    if shutil.which('typescript-language-server', path=str(script_bin())):
        return True, 'typescript-language-server установлен в ' + str(home)
    return False, 'пакет поставлен, но программа не найдена в ' + str(script_bin())


def command_text(executor):
    """/diagnostics in the full-screen interface."""
    manager = getattr(executor, 'diagnostics', None)
    if manager is None:
        return ('Проверки после правок выключены в этом запуске (управляемая копия, внешний исполнитель '
                'или UNICORE_DIAGNOSTICS=0).')
    return manager.status_lines()
