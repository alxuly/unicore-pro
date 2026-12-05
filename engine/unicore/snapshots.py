"""Backups of the project: a snapshot of its files before the agent changes anything, and a restore in one step.

`/undo` and `/rewind` know only the edits made through the edit tools. A command (`rm`, `sed -i`, a formatter, a
build that rewrites files) or an office integration changes files they never saw. So before the first change of
every task — an edit, a command, an integration — the whole project is recorded in a private git repository in
the state folder (`<state>/backups/<project key>/repo.git`, the project's own .git is never touched, and a project
without git works the same). Unchanged files cost nothing: git keeps one copy of every version.

What is recorded: every file git would consider (the project's .gitignore applies), except folders that are
rebuilt anyway (node_modules, .venv, build output) and files that look like secrets (.env, keys) — those stay
only where they are. Files above 20 MB are left out too.

A restore first records the current state («перед восстановлением»), so a restore can itself be undone; then
every recorded file goes back to its content at that moment, and files created after it are removed (only those
the snapshot would have recorded: ignored files are never touched).
"""
import hashlib
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

EXCLUDES = ('.git/', 'node_modules/', '.venv/', 'venv/', '__pycache__/', '.mypy_cache/', '.pytest_cache/', '.ruff_cache/',
            '.tox/', 'dist/', 'build/', 'target/', '.next/', '.gradle/', '.idea/', '.unicore-worktrees/', '*.pyc', '.DS_Store',
            # secrets stay where they are: never copied into the state folder
            '.env', '.env.*', '*.pem', '*.key', '*.p12', '*.pfx', 'id_rsa*', 'id_ed25519*', 'id_ecdsa*', '.secrets.json',
            '*.pass', 'credentials.json', '.netrc', '.npmrc', '.pypirc')
MAX_FILE = 20 * 1024 * 1024
TIMEOUT = 60
KEEP = 300                       # snapshots kept per project; older ones are dropped by `prune`


class SnapshotError(RuntimeError):
    pass


def project_key(project):
    path = str(Path(project).resolve())
    name = ''.join(ch if ch.isalnum() or ch in '-_.' else '-' for ch in Path(path).name)[:40] or 'project'
    return name + '-' + hashlib.sha256(path.encode('utf-8')).hexdigest()[:10]


class ProjectSnapshots:
    def __init__(self, state_dir, project):
        self.project = Path(project).resolve()
        self.home = Path(state_dir) / 'backups' / project_key(self.project)
        self.repo = self.home / 'repo.git'
        self._lock = threading.Lock()
        self._armed = True               # a run without tasks (headless): one snapshot before its first change
        self._reason = ''
        self.disabled = None             # why snapshots are off for this project, in words

    # ------------------------------------------------------------------ git
    def _git(self, *args, check=True, timeout=TIMEOUT, input_text=None, date=None, plain=False):
        from .changes_view import find_git
        git = find_git(self.project)
        if not git:
            raise SnapshotError('git не найден')
        environment = dict(os.environ, GIT_DIR=str(self.repo), GIT_WORK_TREE=str(self.project), GIT_OPTIONAL_LOCKS='0',
                           GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                           GIT_AUTHOR_NAME='unicore', GIT_AUTHOR_EMAIL='unicore@localhost',
                           GIT_COMMITTER_NAME='unicore', GIT_COMMITTER_EMAIL='unicore@localhost')
        for name in ('GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE'):
            environment.pop(name, None)
        if plain:                            # `git init` of the repository itself: no repository to point at yet
            environment.pop('GIT_DIR', None)
            environment.pop('GIT_WORK_TREE', None)
        if date is not None:                 # prune keeps every snapshot's own time
            environment['GIT_AUTHOR_DATE'] = environment['GIT_COMMITTER_DATE'] = '@%d +0000' % int(date)
        command = [git, '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.fsmonitor=false', '-c', 'core.longpaths=true', '-c', 'core.autocrlf=false',
                   '-c', 'core.quotepath=false', '-c', 'gc.auto=0', '-c', 'commit.gpgsign=false', *args]
        try:
            done = subprocess.run(command, cwd=str(self.project), env=environment, capture_output=True, timeout=timeout,
                                  input=input_text.encode('utf-8') if input_text is not None else None,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except subprocess.TimeoutExpired:
            raise SnapshotError('git не уложился в %d с (очень большой проект?)' % timeout) from None
        except OSError as exc:
            raise SnapshotError('git не запустился: %s' % exc) from None
        if check and done.returncode != 0:
            said = (done.stderr or done.stdout or b'').decode('utf-8', 'replace').strip().splitlines()
            raise SnapshotError('git: ' + (said[-1][:200] if said else 'код %d' % done.returncode))
        return done.stdout.decode('utf-8', 'replace')

    def _ready(self):
        if (self.repo / 'HEAD').is_file():
            return
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        from . import platform_compat
        try:
            os.chmod(self.home, 0o700)
            if platform_compat.IS_WINDOWS:
                platform_compat.restrict_to_user(self.home)
        except (OSError, AttributeError):
            pass
        self._git('init', '-q', '--bare', str(self.repo), plain=True)
        (self.repo / 'info').mkdir(exist_ok=True)
        (self.repo / 'info' / 'exclude').write_text('\n'.join(EXCLUDES) + '\n', encoding='utf-8')
        self._git('config', 'core.bare', 'false')
        self._git('config', 'core.worktree', str(self.project))

    # ------------------------------------------------------------------ taking
    def new_turn(self, reason=''):
        """A new task of the person: its first change gets a snapshot."""
        self._armed = True
        self._reason = ' '.join(str(reason or '').split())[:120]

    def before_change(self, what=''):
        """Called before an edit, a command or an integration. Never raises: a backup must not stop the work."""
        if not self._armed or self.disabled:
            return None
        self._armed = False
        try:
            ident = self.take(self._reason or ('перед ' + what if what else 'перед изменением'))
            if int(self._git('rev-list', '--count', 'HEAD', check=False).strip() or 0) > KEEP + 50:
                threading.Thread(target=self._quiet_prune, name='unicore-snapshots-prune', daemon=True).start()
            return ident
        except SnapshotError as exc:
            self.disabled = str(exc)
            return None
        except Exception as exc:  # noqa: BLE001
            self.disabled = type(exc).__name__
            return None

    def _large_files(self):
        """Files above MAX_FILE that git would add: excluded from this snapshot."""
        listing = self._git('ls-files', '-z', '--others', '--cached', '--exclude-standard')
        big = []
        for name in listing.split('\0'):
            if not name:
                continue
            try:
                if (self.project / name).stat().st_size > MAX_FILE:
                    big.append(name)
            except OSError:
                continue
        return big

    def take(self, reason='снимок'):
        """Record the project now. Returns the snapshot id, or the last one when nothing changed since it."""
        with self._lock:
            self._ready()
            self._git('add', '-A', '--ignore-errors', '.', check=False)
            for name in self._large_files():
                self._git('rm', '-q', '--cached', '--ignore-unmatch', '--', name, check=False)
            tree = self._git('write-tree').strip()
            head = self._git('rev-parse', '-q', '--verify', 'HEAD^{tree}', check=False).strip()
            if head and head == tree:
                return self._git('rev-parse', 'HEAD').strip()
            parent = self._git('rev-parse', '-q', '--verify', 'HEAD', check=False).strip()
            args = ['commit-tree', tree] + (['-p', parent] if parent else [])
            commit = self._git(*args, input_text=(reason or 'снимок')[:200] + '\n').strip()
            self._git('update-ref', 'HEAD', commit)
            return commit

    # ------------------------------------------------------------------ looking
    def list(self, limit=100):
        """[{id, when (unix time), reason, files: changed files against the previous snapshot}], newest first."""
        if not (self.repo / 'HEAD').is_file():
            return []
        out = self._git('log', '-n', str(limit), '--format=%H%x1f%ct%x1f%s', '--shortstat', 'HEAD', check=False)
        rows, current = [], None
        for line in out.splitlines():
            if '\x1f' in line:
                ident, when, reason = line.split('\x1f', 2)
                current = {'id': ident, 'when': int(when), 'reason': reason, 'files': 0}
                rows.append(current)
            elif current is not None and 'changed' in line:
                try:
                    current['files'] = int(line.strip().split()[0])
                except (ValueError, IndexError):
                    pass
        return rows

    def changes_since(self, ident):
        """[(status, path)] between snapshot `ident` and the project now (A: appeared since, D: gone, M: changed)."""
        self.take('сравнение')         # the present, recorded (it is also what a restore saves first)
        out = self._git('diff', '--name-status', '-z', '--no-renames', ident, 'HEAD')
        parts = [part for part in out.split('\0') if part]
        return [(parts[index], parts[index + 1]) for index in range(0, len(parts) - 1, 2)]

    # ------------------------------------------------------------------ restoring
    def restore(self, ident):
        """The project as it was at `ident`. The present is recorded first. Returns (saved id, changed paths)."""
        saved = self.take('перед восстановлением')
        with self._lock:
            changed = self._git('diff', '--name-status', '-z', '--no-renames', ident, saved)
            parts = [part for part in changed.split('\0') if part]
            pairs = [(parts[index], parts[index + 1]) for index in range(0, len(parts) - 1, 2)]
            for status, name in pairs:
                target = self.project / name
                if not str(target.resolve()).startswith(str(self.project) + os.sep) and target.resolve() != self.project:
                    raise SnapshotError('путь вне проекта: ' + name)
            appeared = [name for status, name in pairs if status == 'A']     # created after the snapshot
            for name in appeared:
                try:
                    (self.project / name).unlink()
                except FileNotFoundError:
                    pass
            restored = [name for status, name in pairs if status != 'A']
            if restored:
                self._git('checkout', ident, '--', *restored)
            self._git('read-tree', saved)            # the index follows HEAD again: the next snapshot compares right
            for name in appeared:                    # folders left empty by the removal
                parent = (self.project / name).parent
                while parent != self.project:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            return saved, [name for _, name in pairs]

    def prune(self, keep=KEEP):
        """Keep the newest `keep` snapshots (the history is cut, the objects collected)."""
        if not (self.repo / 'HEAD').is_file():
            return 0
        total = int(self._git('rev-list', '--count', 'HEAD', check=False).strip() or 0)
        if total <= keep:
            return 0
        rows = self.list(limit=keep)
        with self._lock:
            parent = None
            for row in rows[:keep][::-1]:            # oldest kept first; it becomes the root
                tree = self._git('rev-parse', row['id'] + '^{tree}').strip()
                args = ['commit-tree', tree] + (['-p', parent] if parent else [])
                parent = self._git(*args, input_text=(row['reason'] or 'снимок') + '\n', date=row['when']).strip()
            self._git('update-ref', 'HEAD', parent)
            self._git('reflog', 'expire', '--expire=now', '--all', check=False)
            self._git('gc', '-q', '--prune=now', check=False, timeout=300)
            return total - keep

    def _quiet_prune(self):
        try:
            self.prune()
        except Exception:  # noqa: BLE001 - an old snapshot more is no harm
            pass

    def size(self):
        total = 0
        for folder, _, files in os.walk(str(self.repo)):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(folder, name))
                except OSError:
                    pass
        return total

    def remove_all(self):
        shutil.rmtree(self.home, ignore_errors=True)


def for_project(state_dir, project):
    if os.environ.get('UNICORE_SNAPSHOTS', '1') == '0' or state_dir is None:
        return None
    try:
        return ProjectSnapshots(state_dir, project)
    except (OSError, ValueError):
        return None
