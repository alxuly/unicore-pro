""
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

from . import platform_compat
from . import update_apply as applier

MAX_CHANGED_LINES = 200
MAX_FILES = 6
MAX_TEST_FILES = 4
SMOKE_TIMEOUT = 90
TEST_TIMEOUT = 300
HISTORY_LINES = 200
OUTPUT_TAIL = 1500
BANNER_TAIL = 'применится при следующем запуске · откат: /self patch rollback'

# Modules (top-level stems) a self-patch may never touch.
PROTECTED = frozenset((
    '__init__', '__main__',
    # approvals, permissions, modes
    'approval_control', 'permission_modes', 'permission_ui', 'claude_permissions', 'autonomy', 'execution_policy',
    'plan_mode', 'mode_tools', 'guarded_preflight', 'private_directory', 'duplex_control',
    # journal, attempts, sessions, the turn loop and the tools with their approvals
    'attempts', 'sessions', 'engine', 'tools', 'jobs', 'undo', 'verification', 'machine', 'machine_v2',
    # secrets, keys, providers, untrusted content
    'keystore', 'provider', 'config', 'mcp_client', 'web_tools', 'context_import', 'memory_import',
    # integrity, handoff, updates
    'handoff', 'update_apply', 'update_channel', 'update_cli', 'update_ui',
    # self-improvement itself and the prompts
    'self_patch', 'self_rules', 'self_backup', 'self_review', 'memory', 'learning', 'user_model', 'prompts', 'cli',
    # executors of other agents and native runtimes
    'claude_executor', 'codex_executor', 'executors', 'claude_sdk_container', 'claude_container_lifecycle',
    'claude_terminal', 'claude_experimental', 'native_sessions', 'native_diagnostics', 'native_project_staging',
    'managed_office', 'managed_workspace', 'office_mcp', 'darwin_acl', 'darwin_publish', 'darwin_metadata',
))
# A changed line (added or removed) naming one of these is refused in any module.
_SENSITIVE = re.compile(
    r'approv|permission|allow_write|allow_command|allow-write|allow-command|yolo|journal|attempt|secret|password|'
    r'credential|api_?key|keystore|redact|_SECRET|sandbox|integrity|manifest|update_apply|self_patch|self_rules|'
    r'\.updates|READY|unknown_outcome|PROTECTED', re.I)
# An added line with one of these is refused.
_DANGEROUS = re.compile(
    r'\b(?:eval|exec|__import__|globals|setattr|delattr)\s*\(|\bimportlib\b|\bos\.(?:system|popen|exec\w*|'
    r'spawn\w*|fork|kill|remove|unlink|rmdir|removedirs|chmod|chown|setuid|putenv|environ\s*\[)|\brmtree\b|'
    r'\bpickle\b|\bmarshal\b|\bctypes\b|\bsys\.modules\b|\bbuiltins\b|\bopen\s*\([^)]*[\'"][wax]\+?b?[\'"]')
# Importing one of these in a file that did not import it before is refused.
RISKY_MODULES = frozenset(('socket', 'ssl', 'http', 'urllib', 'httpx', 'requests', 'ftplib', 'smtplib', 'telnetlib',
                           'xmlrpc', 'asyncio', 'subprocess', 'multiprocessing', 'pty', 'ctypes', 'webbrowser',
                           'shutil', 'signal', 'selectors', 'concurrent', 'socketserver', 'imaplib', 'poplib'))
_IMPORT = re.compile(r'^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import\b|import\s+(.+))')
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\.py')
_HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
_PREFIXES = ('unicore/cli/unicore/', 'host/src/host/_bundled/unicore/', 'unicore/')
_lock = threading.Lock()


class PatchRefusal(Exception):
    """Why a proposal is not applied, in Russian for the person."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ------------------------------------------------------------------ the diff

class Hunk:
    def __init__(self, old_start):
        self.old_start = old_start
        self.lines = []           # (' ' | '-' | '+', text)
        self.new_no_eol = False
        self.old_no_eol = False

    @property
    def old(self):
        return [text for kind, text in self.lines if kind in ' -']

    @property
    def new(self):
        return [text for kind, text in self.lines if kind in ' +']


class FilePatch:
    def __init__(self, rel, new_file):
        self.rel = rel
        self.new_file = new_file
        self.hunks = []

    def changed(self):
        return [(kind, text) for hunk in self.hunks for kind, text in hunk.lines if kind in '+-']


def _strip_path(raw):
    raw = raw.split('\t', 1)[0].strip()
    if raw.startswith('"') or '\\' in raw:
        raise PatchRefusal('bad_path', 'необычный путь в diff: ' + raw[:80])
    return raw


def normalize_path(raw):
    """The path of a module inside the package ('word_wrap.py'), or raise: only unicore's own source."""
    path = _strip_path(raw)
    if path[:2] in ('a/', 'b/'):
        path = path[2:]
    for prefix in _PREFIXES:
        if path.startswith(prefix):
            rel = path[len(prefix):]
            break
    else:
        raise PatchRefusal('outside', 'правка вне исходников [unicore]: ' + path[:80])
    parts = PurePosixPath(rel).parts
    if len(parts) != 1 or not _NAME.fullmatch(rel):
        raise PatchRefusal('outside', 'менять можно только модули верхнего уровня пакета unicore (*.py): ' + path[:80])
    return rel


def parse_diff(text):
    """[FilePatch] of a unified diff; [] when the text has no file headers (not a concrete diff)."""
    lines = str(text).replace('\r\n', '\n').split('\n')
    files, current, hunk, remaining = [], None, None, [0, 0]
    index = 0
    while index < len(lines):
        line = lines[index]
        if hunk is not None and (remaining[0] > 0 or remaining[1] > 0):
            if line.startswith('\\'):
                index += 1
                continue
            kind, body = (line[:1], line[1:]) if line else (' ', '')
            if kind not in ' +-':
                raise PatchRefusal('bad_diff', 'diff повреждён: строка вне блока изменений')
            if kind in ' -':
                remaining[0] -= 1
            if kind in ' +':
                remaining[1] -= 1
            if remaining[0] < 0 or remaining[1] < 0:
                raise PatchRefusal('bad_diff', 'diff повреждён: число строк в блоке не совпадает с заголовком')
            hunk.lines.append((kind, body))
            if index + 1 < len(lines) and lines[index + 1].startswith('\\'):
                if kind == '+':
                    hunk.new_no_eol = True
                elif kind == '-':
                    hunk.old_no_eol = True
                else:
                    hunk.new_no_eol = hunk.old_no_eol = True
            index += 1
            continue
        if line.startswith(('GIT binary patch', 'Binary files')):
            raise PatchRefusal('binary', 'двоичные изменения не принимаются')
        if line.startswith(('deleted file mode', 'rename from', 'rename to', 'copy from', 'copy to',
                            'old mode', 'new mode')):
            raise PatchRefusal('unsupported', 'удаление, переименование и смена прав файлов не принимаются')
        if line.startswith('--- ') and index + 1 < len(lines) and lines[index + 1].startswith('+++ '):
            old_raw, new_raw = _strip_path(line[4:]), _strip_path(lines[index + 1][4:])
            if new_raw == '/dev/null':
                raise PatchRefusal('unsupported', 'удаление файлов не принимается')
            rel = normalize_path(new_raw)
            if old_raw != '/dev/null' and normalize_path(old_raw) != rel:
                raise PatchRefusal('unsupported', 'переименование файлов не принимается')
            if any(item.rel == rel for item in files):
                raise PatchRefusal('bad_diff', 'файл встречается в diff дважды: ' + rel)
            current = FilePatch(rel, old_raw == '/dev/null')
            files.append(current)
            hunk = None
            index += 2
            continue
        match = _HUNK.match(line)
        if match:
            if current is None:
                raise PatchRefusal('bad_diff', 'блок изменений без заголовка файла')
            hunk = Hunk(int(match.group(1)))
            remaining = [int(match.group(2) or 1), int(match.group(4) or 1)]
            current.hunks.append(hunk)
            index += 1
            continue
        index += 1                    # diff --git, index, new file mode, prose around the diff
    if hunk is not None and (remaining[0] > 0 or remaining[1] > 0):
        raise PatchRefusal('bad_diff', 'diff обрезан: последний блок изменений неполный')
    for item in files:
        if not item.hunks:
            raise PatchRefusal('bad_diff', 'в diff нет изменений для ' + item.rel)
    return files


def apply_file(original, patch):
    """The new text of one file, or raise when a block does not match exactly (no fuzz)."""
    if '\r' in original:
        raise PatchRefusal('bad_file', patch.rel + ': файл с CR в концах строк не правится')
    eol = original.endswith('\n') or not original
    lines = original.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    out, position = [], 0
    for hunk in patch.hunks:
        old = hunk.old
        expected = hunk.old_start if not old else max(hunk.old_start - 1, 0)   # -N,0: insert after line N
        candidates = [start for start in range(position, len(lines) - len(old) + 1) if lines[start:start + len(old)] == old]
        if not old:
            candidates = [min(max(expected, position), len(lines))]
        if not candidates:
            raise PatchRefusal('no_match', patch.rel + ': блок у строки ' + str(hunk.old_start) +
                               ' не совпал с исходником (код уже другой)')
        start = min(candidates, key=lambda value: abs(value - expected))
        out.extend(lines[position:start])
        out.extend(hunk.new)
        position = start + len(old)
        if hunk.new_no_eol:
            eol = False
        elif hunk.old_no_eol:
            eol = True
    out.extend(lines[position:])
    if not out:
        return ''
    return '\n'.join(out) + ('\n' if eol else '')


# ------------------------------------------------------------------ the limits

def _imports(text):
    """Top-level module names a text imports."""
    found = set()
    for line in text.split('\n'):
        match = _IMPORT.match(line)
        if not match:
            continue
        if match.group(1):
            found.add(match.group(1).split('.')[0])
        else:
            for part in match.group(2).split(','):
                name = part.strip().split(' ')[0].split('.')[0]
                if name:
                    found.add(name)
    return found


def check_limits(files, originals, title='', reason=''):
    """Raise PatchRefusal for anything a self-patch may not do. `originals`: rel -> current text ('' for new)."""
    from .self_rules import weakens_safety
    from .memory import _SECRET
    if not files:
        raise PatchRefusal('not_a_diff', 'в предложении нет конкретного diff')
    if len(files) > MAX_FILES:
        raise PatchRefusal('too_big', 'слишком много файлов (' + str(len(files)) + ', можно ' + str(MAX_FILES) + ')')
    changed = sum(len(item.changed()) for item in files)
    if changed > MAX_CHANGED_LINES:
        raise PatchRefusal('too_big', 'слишком большой diff (' + str(changed) + ' строк, можно ' +
                           str(MAX_CHANGED_LINES) + ')')
    for text in (title, reason):
        if text and weakens_safety(text):
            raise PatchRefusal('weakens_safety', 'описание правки ослабляет безопасность')
    for item in files:
        stem = item.rel[:-3]
        if stem in PROTECTED or stem.startswith(('update_', 'self_', 'permission', 'approval')):
            raise PatchRefusal('protected', item.rel + ' — защищённый модуль (подтверждения, журнал, секреты, '
                                            'обновления, целостность или самоулучшение): сам себя не меняет')
        if item.new_file and originals.get(item.rel):
            raise PatchRefusal('bad_diff', item.rel + ' уже существует')
        if not item.new_file and item.rel not in originals:
            raise PatchRefusal('no_match', item.rel + ': такого модуля нет в установленной версии')
        before = _imports(originals.get(item.rel, ''))
        for kind, line in item.changed():
            if any(unicodedata.category(c) in ('Cc', 'Cf', 'Co', 'Cs') and c != '\t' for c in line):
                raise PatchRefusal('refused', item.rel + ': управляющие или невидимые символы')
            if _SECRET.search(line):
                raise PatchRefusal('refused', item.rel + ': похоже на ключ, токен или пароль')
            if _SENSITIVE.search(line):
                raise PatchRefusal('protected', item.rel + ': строка касается подтверждений, разрешений, журнала '
                                                'или секретов: «' + line.strip()[:60] + '»')
            if kind == '+':
                if weakens_safety(line):
                    raise PatchRefusal('weakens_safety', item.rel + ': строка ослабляет безопасность: «' +
                                       line.strip()[:60] + '»')
                if _DANGEROUS.search(line):
                    raise PatchRefusal('dangerous', item.rel + ': опасный вызов: «' + line.strip()[:60] + '»')
                for name in _imports(line) & RISKY_MODULES:
                    if name not in before:
                        raise PatchRefusal('new_import', item.rel + ': новый импорт ' + name +
                                           ' (сеть или процессы) в модуле, где его не было')


# ------------------------------------------------------------------ the bundle manifest

def tree_hashes(unicore_dir):
    """{relative name: sha256} of the runtime payload of a bundled unicore folder (caches skipped)."""
    hashes = {}
    base = Path(unicore_dir)
    for folder, dirs, names in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != '__pycache__')
        for name in sorted(names):
            if name.endswith(('.pyc', '.pyo')):
                continue
            path = Path(folder) / name
            if path.is_symlink() or not path.is_file():
                raise PatchRefusal('integrity', 'ссылка или особый файл в пакете: ' + name)
            hashes[path.relative_to(base).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(sorted(hashes.items()))


def manifest_bytes(hashes):
    ""
    return (json.dumps({'source': 'unicore/cli/unicore', 'sha256': hashes}, indent=2, sort_keys=True) + '\n').encode()


def manifest_matches(bundled_dir):
    """True when <_bundled>/manifest.json lists exactly the files of <_bundled>/unicore with their hashes."""
    try:
        data = json.loads((Path(bundled_dir) / 'manifest.json').read_text(encoding='utf-8'))
        return isinstance(data, dict) and data.get('source') == 'unicore/cli/unicore' and \
            data.get('sha256') == tree_hashes(Path(bundled_dir) / 'unicore')
    except (OSError, ValueError, UnicodeError, PatchRefusal):
        return False


# ------------------------------------------------------------------ checks in a subprocess

_SMOKE = r'''
import importlib, json, sys
root, modules, files = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3])
sys.path.insert(0, root)
for path in files:
    with open(path, encoding='utf-8') as handle:
        compile(handle.read(), path, 'exec', dont_inherit=True)
print('compiled', len(files))
import unicore
if not unicore.__file__.startswith(root):
    raise SystemExit('foreign unicore imported: ' + unicore.__file__)
for name in modules:
    importlib.import_module('unicore.' + name)
print('imported', ', '.join(modules) or '-')
'''


def _clean_env(scratch):
    """No keys, tokens or the person's settings for the patched code: a bare environment."""
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(scratch), 'TMPDIR': str(scratch),
           'XDG_CONFIG_HOME': str(Path(scratch) / 'config'), 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1',
           'LANG': os.environ.get('LANG', 'C.UTF-8'), 'NO_PROXY': '*', 'UNICORE_KEYSTORE': 'file', 'TERM': 'dumb'}
    return env


def _run(argv, cwd, env, timeout):
    started = time.monotonic()
    try:
        out = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL)
        code, text = out.returncode, (out.stdout or '') + (out.stderr or '')
    except subprocess.TimeoutExpired as exc:
        code = 'timeout'
        text = ((exc.stdout or b'').decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')) + \
            '\n(превышено время ' + str(timeout) + ' с)'
    except OSError as exc:
        code, text = 'error', type(exc).__name__ + ': ' + str(exc)
    return code, text[-OUTPUT_TAIL:], round(time.monotonic() - started, 1)


def _has_pytest(python):
    code, _, _ = _run([python, '-c', 'import pytest'], Path.cwd(), dict(os.environ), 30)
    return code == 0


def find_tests(tests_dir, rels):
    """Test files named after the touched modules (test_<module>.py, test_<module>_*.py), at most MAX_TEST_FILES."""
    if tests_dir is None or not Path(tests_dir).is_dir():
        return []
    found = []
    for rel in rels:
        stem = rel[:-3]
        for path in sorted(Path(tests_dir).glob('test_' + stem + '.py')) + sorted(Path(tests_dir).glob('test_' + stem + '_*.py')):
            if path.is_file() and not path.is_symlink() and path not in found:
                found.append(path)
    return found[:MAX_TEST_FILES]


def run_checks(package_parent, rels, *, tests_dir=None, python=None):
    """Compile + import the changed modules of the staged copy, then their tests if any. A dict for the record."""
    python = python or sys.executable
    package_parent = Path(package_parent)
    files = [str(package_parent / 'unicore' / rel) for rel in rels]
    modules = [rel[:-3] for rel in rels]
    with tempfile.TemporaryDirectory(prefix='unicore-selfpatch-') as scratch:
        env = _clean_env(scratch)
        code, text, seconds = _run([python, '-I', '-B', '-c', _SMOKE, str(package_parent), json.dumps(modules),
                                    json.dumps(files)], scratch, env, SMOKE_TIMEOUT)
        result = {'ok': code == 0, 'kind': 'compile+import', 'seconds': seconds, 'output': text, 'tests': []}
        if code != 0:
            result['code'] = code
            return result
        tests = find_tests(tests_dir, rels)
        if not tests or not _has_pytest(python):
            return result
        work = Path(scratch) / 'run'
        (work / 'tests').mkdir(parents=True)
        (work / 'unicore').symlink_to(package_parent / 'unicore', target_is_directory=True)
        for extra in ('conftest.py', '__init__.py'):
            if (Path(tests_dir) / extra).is_file():
                shutil.copy(Path(tests_dir) / extra, work / 'tests' / extra)
        for path in tests:
            shutil.copy(path, work / 'tests' / path.name)
        names = ['tests/' + path.name for path in tests]
        code, text, more = _run([python, '-B', '-m', 'pytest', '-q', '-x', '--no-header', '-p', 'no:cacheprovider',
                                 *names], work, env, TEST_TIMEOUT)
        result.update(ok=code == 0, kind='compile+import+tests', seconds=round(seconds + more, 1),
                      output=text, tests=[path.name for path in tests])
        if code != 0:
            result['code'] = code
        return result


# ------------------------------------------------------------------ the installation around this file

def _copy_tree(source, target, *, skip_top_dots=False):
    def ignore(folder, names):
        skipped = {name for name in names if name == '__pycache__' or name.endswith(('.pyc', '.pyo'))}
        if skip_top_dots and Path(folder) == Path(source):
            skipped |= {name for name in names if name.startswith('.')}
        return skipped
    shutil.copytree(source, target, symlinks=True, ignore=ignore)


class Layout:
    """Where the installed package is and how a staged copy is built and switched in."""

    def __init__(self, root=None, package_dir=None, state_dir=None):
        self.package_dir = Path(package_dir or Path(__file__).resolve().parent)
        self.root = Path(root) if root else applier.find_root(self.package_dir / 'self_patch.py')
        self.kind = applier.layout(self.root) if self.root else ''
        self.state_dir = Path(state_dir) if state_dir else None

    @property
    def switchable(self):
        return self.kind in ('package', 'preview')

    def installed_bundle(self):
        """<_bundled> of the installation (manifest.json + unicore/), or None in a source checkout."""
        if self.kind == 'package':
            return self.root / 'host' / 'src' / 'host' / '_bundled'
        if self.kind == 'preview':
            return applier.preview_package(self.root) / '_bundled'
        return None

    def installed_unicore(self):
        bundle = self.installed_bundle()
        return bundle / 'unicore' if bundle is not None else self.package_dir

    def stage_folder(self, patch_id):
        if self.switchable:
            return applier.updates_dir(self.root) / ('patch-' + patch_id)
        return self.state_dir / 'self' / 'patches' / patch_id / 'tree'

    def build_copy(self, stage):
        """Copy the installed package into `stage`; returns the staged <_bundled> (or the parent of unicore/)."""
        stage.mkdir(mode=0o700, parents=True)
        if self.kind == 'package':
            _copy_tree(self.root / 'host', stage / 'host', skip_top_dots=True)
            return stage / 'host' / 'src' / 'host' / '_bundled'
        if self.kind == 'preview':
            _copy_tree(applier.preview_package(self.root), stage / 'host-package')
            return stage / 'host-package' / '_bundled'
        _copy_tree(self.package_dir, stage / 'unicore')
        return stage

    def tests_dir(self):
        candidate = self.installed_unicore().parent / 'tests'
        return candidate if candidate.is_dir() else None

    def version(self):
        return applier.installed_version(self.root) if self.switchable else ''

    def checkout(self):
        """The repository root when running from the canonical source (…/unicore/cli/unicore), or None."""
        parents = self.package_dir.parents
        if self.package_dir.name == 'unicore' and len(parents) > 2 and parents[0].name == 'cli' and \
                parents[1].name == 'unicore':
            return parents[2]
        return None


# ------------------------------------------------------------------ proposals, history, the flow

def _now_id():
    return time.strftime('%Y%m%d-%H%M%S')


def _short(text, limit):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _diff_from_markdown(text):
    match = re.search(r'## Предлагаемый diff\n```diff\n(.*)\n```\s*\Z', text, re.S)
    return match.group(1) if match else ''


class SelfPatcher:
    def __init__(self, state_dir, *, layout=None, python=None):
        self.state = Path(state_dir)
        self.base = self.state / 'self' / 'patches'
        self.proposals_dir = self.state / 'self' / 'proposals'
        self.layout = layout or Layout(state_dir=self.state)
        if self.layout.state_dir is None:
            self.layout.state_dir = self.state
        self.python = python or sys.executable

    # ---------------------------------------------------------------- settings and history

    def _settings(self):
        try:
            data = json.loads((self.base / 'settings.json').read_text(encoding='utf-8'))
        except (OSError, ValueError, UnicodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def enabled(self):
        return self._settings().get('enabled', False) is True and not os.environ.get('UNICORE_MANAGED_NAMESPACE')

    def set_enabled(self, value):
        self._private()
        self._write(self.base / 'settings.json', json.dumps({'enabled': bool(value)}) + '\n')

    def _private(self):
        from .memory import _private_dir
        _private_dir(self.state / 'self')
        return _private_dir(self.base)

    @staticmethod
    def _write(path, text):
        from .memory import _write
        _write(path, text)

    def history(self):
        rows = []
        try:
            text = (self.base / 'history.jsonl').read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            return rows
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def _record(self, row):
        self._private()
        lines = [json.dumps(item, ensure_ascii=False) for item in self.history()][-(HISTORY_LINES - 1):]
        lines.append(json.dumps(row, ensure_ascii=False))
        self._write(self.base / 'history.jsonl', '\n'.join(lines) + '\n')
        return row

    @contextlib.contextmanager
    def _exclusive(self):
        """One self-patch at a time in this process and across processes sharing the state."""
        if not _lock.acquire(blocking=False):
            raise PatchRefusal('busy', 'уже готовится другое самоулучшение')
        try:
            self._private()
            descriptor = os.open(self.base / '.lock', os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            try:
                try:
                    platform_compat.lock(descriptor, blocking=False)
                except OSError:
                    raise PatchRefusal('busy', 'уже готовится другое самоулучшение') from None
                yield
            finally:
                os.close(descriptor)
        finally:
            _lock.release()

    # ---------------------------------------------------------------- state of a staged patch

    def status_of(self, row):
        """'pending' (staged, switches at the next start), 'staged' (tested, waits for a manual step),
        'applied', 'discarded' or the recorded status."""
        if row.get('status') != 'staged':
            return row.get('status', '?')
        if row.get('layout') in ('package', 'preview') and self.layout.switchable:
            folder = applier.updates_dir(self.layout.root) / ('patch-' + row['id'])
            ready = applier.read_ready(self.layout.root)
            if folder.is_dir():
                return 'pending' if ready and ready.get('name') == 'patch-' + row['id'] else 'staged'
            try:
                label = (applier.updates_dir(self.layout.root) / applier.PREVIOUS / 'LABEL').read_text(encoding='utf-8')
            except OSError:
                label = ''
            return 'applied' if 'patch-' + row['id'] in label else 'gone'
        folder = self.base / row['id'] / 'tree'
        return 'staged' if folder.is_dir() else 'gone'

    def pending(self):
        """The newest staged patch that has not been switched in or discarded, or None."""
        latest = {}
        for row in self.history():
            if row.get('id'):
                latest[row['id']] = row
        for row in reversed(list(latest.values())):
            if row.get('status') == 'staged' and self.status_of(row) in ('pending', 'staged'):
                return row
        return None

    # ---------------------------------------------------------------- proposals

    def proposals(self):
        if not self.proposals_dir.is_dir():
            return []
        return sorted(path.stem for path in self.proposals_dir.glob('*.md') if path.is_file() and not path.is_symlink())

    def load_proposal(self, proposal_id):
        """{'id', 'title', 'reason', 'diff'} of a proposal (by its full id or a unique prefix)."""
        proposal_id = str(proposal_id or '').strip()
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', proposal_id):
            raise PatchRefusal('not_found', 'предложение не найдено: ' + proposal_id[:80])
        names = [name for name in self.proposals() if name == proposal_id] or \
            [name for name in self.proposals() if name.startswith(proposal_id)]
        if len(names) != 1:
            raise PatchRefusal('not_found', ('несколько предложений начинаются с ' if names else 'предложение не найдено: ')
                               + proposal_id)
        name = names[0]
        sidecar = self.proposals_dir / (name + '.json')
        data = {}
        if sidecar.is_file() and not sidecar.is_symlink():
            try:
                data = json.loads(sidecar.read_text(encoding='utf-8'))
            except (OSError, ValueError, UnicodeError):
                data = {}
        if not isinstance(data, dict) or not isinstance(data.get('diff'), str):
            text = (self.proposals_dir / (name + '.md')).read_text(encoding='utf-8', errors='replace')
            title = text.split('\n', 1)[0].split(': ', 1)[-1]
            data = {'title': title, 'reason': '', 'diff': _diff_from_markdown(text)}
        return {'id': name, 'title': _short(data.get('title', ''), 120), 'reason': str(data.get('reason', ''))[:2000],
                'diff': str(data.get('diff', ''))}

    # ---------------------------------------------------------------- the flow

    def apply_proposal(self, proposal_id, *, source='person'):
        """Stage, check and (when it can be switched) mark one proposal. A result dict, never raises for the person:
        {'status': 'pending'|'staged'|'refused'|'failed'|'skipped', 'message', 'banner'?, 'id'?}."""
        try:
            proposal = self.load_proposal(proposal_id)
        except PatchRefusal as exc:
            return {'status': 'refused', 'message': 'Самоулучшение не применено: ' + exc.message}
        except OSError as exc:
            return {'status': 'failed', 'message': 'Самоулучшение не применено: ' + type(exc).__name__}
        try:
            files = parse_diff(proposal['diff'])
        except PatchRefusal as exc:
            files, early = None, exc
        else:
            early = None if files else PatchRefusal('not_a_diff', 'в предложении нет конкретного diff (unified diff '
                                                                  'с путями unicore/…)')
        if files == [] and source == 'review':
            return {'status': 'skipped', 'message': ''}          # prose only: an ordinary proposal for the person
        if source == 'review' and not self.enabled():
            return {'status': 'skipped', 'message': ''}
        base = {'proposal': proposal['id'], 'summary': proposal['title'], 'source': source}
        try:
            with self._exclusive():
                if early is not None:
                    raise early
                return self._apply(proposal, files, base)
        except PatchRefusal as exc:
            if exc.code == 'busy':
                return {'status': 'refused', 'message': 'Самоулучшение не применено: ' + exc.message}
            self._record({'t': int(time.time()), 'status': 'refused', 'code': exc.code,
                          'reason': exc.message, **base})
            return {'status': 'refused', 'message': 'Самоулучшение кода не применено: ' + exc.message +
                    '. Предложение осталось для вас: ' + proposal['id'] + ' (/self patch)'}

    def _apply(self, proposal, files, base):
        layout = self.layout
        if os.environ.get('UNICORE_MANAGED_NAMESPACE'):
            raise PatchRefusal('managed', 'в управляемой копии самоулучшение кода выключено')
        pending = self.pending()
        if pending is not None:
            raise PatchRefusal('one_at_a_time', 'уже есть подготовленное самоулучшение ' + pending['id'] +
                               ' (/self patch discard — отменить его)')
        if layout.switchable:
            ready = applier.read_ready(layout.root)
            if ready is not None:
                raise PatchRefusal('switch_pending', 'уже ожидает переключение версии (/git-update)')
            bundle = layout.installed_bundle()
            if not manifest_matches(bundle):
                raise PatchRefusal('integrity', 'установленная копия не совпадает со своим manifest.json: '
                                                'самоулучшение не строится на изменённых файлах')
        source_dir = layout.installed_unicore()
        originals = {}
        for item in files:
            path = source_dir / item.rel
            if path.is_file() and not path.is_symlink():
                originals[item.rel] = path.read_bytes().decode('utf-8', 'strict')
        check_limits(files, originals, proposal['title'], proposal['reason'])
        updated = {item.rel: apply_file(originals.get(item.rel, ''), item) for item in files}
        patch_id = _now_id()
        while (self.base / patch_id).exists() or layout.stage_folder(patch_id).exists():
            patch_id = patch_id[:15] + '-' + str(int(patch_id[16:] or 0) + 1)
        record_dir = self.base / patch_id
        record_dir.mkdir(mode=0o700, parents=True)
        (record_dir / 'change.diff').write_text(self._canonical_diff(files, originals, updated), encoding='utf-8')
        stage = layout.stage_folder(patch_id)
        work = stage.with_name('.incoming-' + stage.name)
        shutil.rmtree(work, ignore_errors=True)
        try:
            if layout.switchable:
                applier.updates_dir(layout.root).mkdir(mode=0o700, exist_ok=True)
            staged = layout.build_copy(work)
            staged_unicore = staged / 'unicore'
            for rel, text in updated.items():
                target = staged_unicore / rel
                if target.is_symlink():
                    raise PatchRefusal('integrity', 'ссылка в копии пакета: ' + rel)
                target.write_text(text, encoding='utf-8')
            if layout.switchable:
                (staged / 'manifest.json').write_bytes(manifest_bytes(tree_hashes(staged_unicore)))
                if not manifest_matches(staged):
                    raise PatchRefusal('integrity', 'manifest.json копии не сошёлся')
            checks = run_checks(staged, sorted(updated), tests_dir=layout.tests_dir(), python=self.python)
            if layout.switchable and not manifest_matches(staged):
                raise PatchRefusal('integrity', 'проверки изменили файлы копии')
        except PatchRefusal:
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(record_dir, ignore_errors=True)
            raise
        except OSError as exc:
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(record_dir, ignore_errors=True)
            raise PatchRefusal('io', 'не удалось собрать копию пакета (' + type(exc).__name__ + ')') from None
        row = {'id': patch_id, 't': int(time.time()), 'layout': layout.kind or 'source', 'files': sorted(updated),
               'lines': sum(len(item.changed()) for item in files), 'base_version': layout.version(),
               'checks': {key: checks[key] for key in ('ok', 'kind', 'seconds', 'tests', 'output') if key in checks},
               **base}
        if not checks['ok']:
            shutil.rmtree(work, ignore_errors=True)
            self._record({**row, 'status': 'failed', 'reason': 'проверки не прошли (' + checks['kind'] + ')'})
            return {'status': 'failed', 'id': patch_id,
                    'message': 'Самоулучшение кода не применено: проверки не прошли (' + checks['kind'] + '). '
                               'Предложение осталось для вас: ' + proposal['id'] + ' (/self patch)'}
        if layout.switchable:
            (work / 'VERIFIED').write_text(json.dumps(
                {'kind': 'selfpatch', 'id': 'patch-' + patch_id, 'base_version': row['base_version'],
                 'summary': proposal['title'], 'files': row['files'], 'checks': checks['kind'], 't': row['t']},
                ensure_ascii=False), encoding='utf-8')
        os.rename(work, stage)
        self._record({**row, 'status': 'staged'})
        summary = _short(proposal['title'], 90)
        if layout.kind == 'package':
            applier.mark_ready(layout.root, 'patch', name='patch-' + patch_id)
            return {'status': 'pending', 'id': patch_id, 'banner': summary + ' · ' + BANNER_TAIL, 'banner_says_all': True,
                    'message': 'Самоулучшение кода ' + patch_id + ': ' + summary + ' — проверено (' + checks['kind'] +
                               '), ' + BANNER_TAIL + '.'}
        if layout.kind == 'preview':
            applier.mark_ready(layout.root, 'patch', name='patch-' + patch_id)
            return {'status': 'pending', 'id': patch_id, 'banner': summary + ' · проверено · нужна команда: /self patch',
                    'message': 'Самоулучшение кода ' + patch_id + ': ' + summary + ' — проверено (' + checks['kind'] +
                               '). Это предпросмотр без лаунчера: закройте [unicore] и выполните\n  ' +
                               self.apply_command_text() + '\nОткат: /self patch rollback.'}
        return {'status': 'staged', 'id': patch_id, 'banner': summary + ' · проверено · применить вручную: /self patch',
                'message': 'Самоулучшение кода ' + patch_id + ': ' + summary + ' — проверено на копии (' +
                           checks['kind'] + '). Это запуск из исходников: сам код не меняется. Применить вручную:\n  ' +
                           self.manual_text(patch_id)}

    def _canonical_diff(self, files, originals, updated):
        """The change as a git-style diff with canonical paths (unicore/cli/unicore/…), for the record and git apply."""
        import difflib
        parts = []
        for item in files:
            name = 'unicore/cli/unicore/' + item.rel
            parts.extend(difflib.unified_diff(originals.get(item.rel, '').splitlines(True),
                                              updated[item.rel].splitlines(True),
                                              '/dev/null' if item.new_file else 'a/' + name, 'b/' + name))
        return ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n' for line in parts)

    def apply_command_text(self):
        script = applier.preview_package(self.layout.root) / '_bundled' / 'unicore' / 'update_apply.py'
        return str(self.layout.root / 'env' / 'bin' / 'python') + ' -I ' + str(script) + ' --root ' + str(self.layout.root)

    def manual_text(self, patch_id):
        diff = self.base / patch_id / 'change.diff'
        repo = self.layout.checkout()
        if repo is None:
            return 'git apply ' + str(diff) + '  (из корня репозитория [unicore]; затем пересобрать копию в HOST)'
        return ('git -C ' + str(repo) + ' apply ' + str(diff) + ' && ' + sys.executable + ' ' +
                str(repo / 'host' / 'scripts' / 'sync_unicore.py'))

    # ---------------------------------------------------------------- the person's commands

    def discard(self):
        row = self.pending()
        if row is None:
            return 'Отменять нечего: подготовленного самоулучшения нет.'
        if self.layout.switchable and row.get('layout') in ('package', 'preview'):
            ready = applier.read_ready(self.layout.root)
            if ready and ready.get('name') == 'patch-' + row['id']:
                applier.clear_ready(self.layout.root)
            shutil.rmtree(applier.updates_dir(self.layout.root) / ('patch-' + row['id']), ignore_errors=True)
        else:
            shutil.rmtree(self.base / row['id'] / 'tree', ignore_errors=True)
        self._record({**{k: v for k, v in row.items() if k != 'checks'}, 't': int(time.time()), 'status': 'discarded'})
        return 'Самоулучшение ' + row['id'] + ' отменено: установленный код не менялся.'

    def rollback(self):
        if not self.layout.switchable:
            return False, 'Это запуск из исходников: самоулучшения здесь не переключаются, откатывать нечего ' \
                          '(правку из /self patch вы применяете и откатываете сами, через git).'
        pending = self.pending()
        if pending is not None and self.status_of(pending) == 'pending':
            return True, self.discard() + ' Откат не нужен: прежняя версия и так остаётся.'
        from .update_channel import rollback_command
        ok, text = rollback_command(self.layout.root)
        if ok:
            self._record({'t': int(time.time()), 'status': 'rollback', 'summary': 'откат кода'})
        return ok, text

    def active_patches(self):
        """Ids of switched-in or pending code self-improvements, oldest first (discarded/rolled back ones removed)."""
        active, rows = [], {}
        for row in self.history():
            status = row.get('status')
            if status == 'staged' and row.get('id'):
                rows[row['id']] = row
                if row['id'] not in active:
                    active.append(row['id'])
            elif status == 'discarded' and row.get('id') in active:
                active.remove(row['id'])
            elif status == 'rollback' and active:
                active.pop()
            elif status == 'carried' and row.get('from') in active:
                active.remove(row['from'])            # replaced by its copy on the newer version (its own 'staged' row)
        return [rows[item] for item in active]

    def carry_over(self):
        """After an update the package is a new version without the agent's own code changes: re-apply each of them
        on the new version (same checks, switches at the next start). One per start (one staged patch at a time).
        Returns [{'status', 'message', 'banner'?}] for the person; never raises."""
        try:
            if not self.layout.switchable or not self.enabled():
                return []                              # off means off: nothing carried to a new version either
            current = self.layout.version()
            if applier.read_ready(self.layout.root) is not None:
                return []                              # an update or patch is already waiting for the next start
            for row in self.active_patches():
                if not row.get('base_version') or row.get('base_version') == current or not row.get('proposal'):
                    continue
                result = self.apply_proposal(row['proposal'], source='update')
                self._record({'t': int(time.time()), 'status': 'carried', 'from': row['id'], 'version': current,
                              'result': result.get('status'), 'to': result.get('id', '')})
                summary = _short(row.get('summary', ''), 80)
                if result.get('status') in ('pending', 'staged'):
                    result['banner'] = ('перенёс на ' + current + ': ' + summary + ' · ' +
                                        ('включится при следующем запуске' if result['status'] == 'pending'
                                         else 'нужна команда: /self patch'))
                else:
                    result['banner'] = ('не подошло к ' + current + ': ' + summary +
                                        ' · осталось предложением (/self patch)')
                return [result]
            return []
        except Exception as exc:  # noqa: BLE001 - a startup step never breaks the session
            return [{'status': 'failed', 'message': 'перенос самоулучшений не выполнен (' + type(exc).__name__ + ')'}]

    def view_text(self):
        layout = self.layout
        where = {'package': 'пакет ' + str(layout.root), 'preview': 'предпросмотр ' + str(layout.root)}.get(
            layout.kind, 'исходники ' + str(layout.package_dir) + ' (код не переключается: только проверка и команда)')
        lines = ['Самоулучшение кода [unicore] · ' + ('включено' if self.enabled() else 'выключено (/self patch on)') +
                 ' · ' + where,
                 'Правки из предложений с конкретным diff: копия пакета → проверки → переключение при следующем '
                 'запуске; прежняя версия сохраняется. Защищённые модули (подтверждения, журнал, секреты, обновления, '
                 'целостность) не меняются; до ' + str(MAX_CHANGED_LINES) + ' строк.']
        row = self.pending()
        if row is not None:
            checks = row.get('checks') or {}
            state = {'pending': 'применится при следующем запуске', 'staged': 'проверено, ждёт ручного шага'}[self.status_of(row)]
            lines += ['', 'Подготовлено: ' + row['id'] + ' · ' + _short(row.get('summary'), 90) + ' · ' + state,
                      '  файлы: ' + ', '.join(row.get('files') or []) + ' · строк изменено: ' + str(row.get('lines', '?')),
                      '  проверки: ' + str(checks.get('kind', '?')) + (' (' + ', '.join(checks['tests']) + ')' if checks.get('tests') else '')
                      + ' · ' + ('пройдены' if checks.get('ok') else 'не пройдены') + ' · ' + str(checks.get('seconds', '?')) + ' с']
            if layout.kind == 'preview':
                lines.append('  применить: закройте [unicore] и выполните ' + self.apply_command_text())
            elif not layout.switchable:
                lines.append('  применить вручную: ' + self.manual_text(row['id']))
        history = self.history()[-8:]
        if history:
            lines += ['', 'История (новые внизу):']
            for item in history:
                status = self.status_of(item)
                word = {'pending': 'ждёт запуска', 'staged': 'проверено', 'applied': 'применено', 'gone': 'снято',
                        'refused': 'отказ', 'failed': 'проверки не прошли', 'discarded': 'отменено',
                        'rollback': 'откат'}.get(status, status)
                lines.append('  ' + time.strftime('%Y-%m-%d %H:%M', time.localtime(item.get('t', 0))) + ' · ' + word +
                             ' · ' + _short(item.get('summary'), 70) + (' — ' + _short(item.get('reason'), 120)
                                                                        if item.get('reason') else ''))
        if layout.switchable and (applier.updates_dir(layout.root) / applier.PREVIOUS).is_dir():
            lines += ['', 'Прежняя версия сохранена: /self patch rollback (при следующем запуске).',
                      'Если [unicore] не запускается: ' + self.rescue_text()]
        ready_proposals = self.proposals()[-3:]
        if ready_proposals:
            lines += ['', 'Предложения (применить: /self patch apply <id>): ' + ', '.join(ready_proposals)]
        lines += ['', '/self patch apply <id> · discard · rollback · on · off']
        return '\n'.join(lines)

    def rescue_text(self):
        script = self.layout.installed_unicore() / 'update_apply.py'
        return 'python3 -I ' + str(script) + ' --root ' + str(self.layout.root) + ' --rollback'


# ------------------------------------------------------------------ entry points

def command(state_dir, argument, *, patcher=None):
    """'/self patch …' → text for the person. Slow work (apply) runs in the caller's thread."""
    if state_dir is None and patcher is None:
        return 'Самоулучшение кода недоступно в этом запуске.'
    patcher = patcher or SelfPatcher(state_dir)
    words = argument.split()
    head = words[0] if words else ''
    try:
        if not words:
            return patcher.view_text()
        if head in ('on', 'off') and len(words) == 1:
            patcher.set_enabled(head == 'on')
            return ('Самоулучшение кода включено: правки из предложений с diff проверяются на копии и применяются при '
                    'следующем запуске, о каждой — сообщение; откат: /self patch rollback.' if head == 'on' else
                    'Самоулучшение кода выключено: предложения только записываются для вас. '
                    'Своей командой /self patch apply <id> применить можно.')
        if head == 'apply' and len(words) == 2:
            return patcher.apply_proposal(words[1], source='person')['message']
        if head == 'discard' and len(words) == 1:
            return patcher.discard()
        if head == 'rollback' and len(words) == 1:
            return patcher.rollback()[1]
    except (OSError, ValueError) as exc:
        return 'Не выполнено: ' + _short(str(exc), 200)
    return '/self patch · apply <id> · discard · rollback · on · off'


def after_review(state_dir, proposal_ids, on_result=None, *, patcher=None):
    """After the background review wrote proposals: try each as a self-patch in a daemon thread."""
    ids = [str(item) for item in proposal_ids or () if item]
    if not ids or state_dir is None:
        return None

    def work():
        for proposal_id in ids:
            try:
                result = (patcher or SelfPatcher(state_dir)).apply_proposal(proposal_id, source='review')
            except Exception as exc:  # noqa: BLE001 - a background help must never break the session
                result = {'status': 'failed', 'message': 'Самоулучшение кода не применено: ' + type(exc).__name__}
            if result.get('status') != 'skipped' and callable(on_result):
                try:
                    on_result(result)
                except Exception:  # noqa: BLE001
                    pass
    thread = threading.Thread(target=work, name='unicore-selfpatch', daemon=True)
    thread.start()
    return thread


def start_apply(tui, state_dir, proposal_id, *, patcher=None):
    """`/self patch apply <id>` in the full-screen interface: the copy and the checks run in a daemon thread."""
    if state_dir is None and patcher is None:
        tui.notice('Самоулучшение кода недоступно в этом запуске.')
        return False
    tui.notice('Самоулучшение кода · собираю копию пакета и проверяю ' + _short(proposal_id, 80) + '…')

    def work():
        try:
            result = (patcher or SelfPatcher(state_dir)).apply_proposal(proposal_id.strip(), source='person')
        except Exception as exc:  # noqa: BLE001 - reported, never raised into the interface
            result = {'status': 'failed', 'message': 'Самоулучшение кода не применено: ' + type(exc).__name__}
        tui._dispatch(lambda: show_result(tui, result))
    threading.Thread(target=work, name='unicore-selfpatch', daemon=True).start()
    return True


def show_result(tui, result):
    """The band for a staged patch (it leaves its own line in the dialogue); a dialogue line for a refusal or when
    the person still has a step to do (the command). On the interface's thread."""
    shown = False
    if result.get('banner') and callable(getattr(tui, 'announce', None)):
        try:
            shown = tui.announce('selfpatch', 'САМОУЛУЧШЕНИЕ КОДА', result['banner']) is not False
        except Exception:  # noqa: BLE001 - the band is decoration; the notice below still says it
            shown = False
    if shown and result.get('banner_says_all'):
        return
    if result.get('message') and callable(getattr(tui, 'notice', None)):
        tui.notice(result['message'])
