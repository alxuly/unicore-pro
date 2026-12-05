"""Which project this is — by its repository, not by the path of the folder (3.12).

Project memory (MEMORY.md, its archive, usage, incidents, the map) used to live under a hash of the folder's path:
rename the folder, move it, clone it again or open it from WSL instead of macOS, and [unicore] met a stranger with
an empty memory. Now a folder inside a git repository is known by the repository's first commit plus the folder's
place inside it (two subprojects of one monorepo stay apart):

    memory/projects/git-<hash of root commit + relative path>

A folder without git keeps the old path key. The identity of a path is computed once (one `git rev-list
--max-parents=0`, bounded in time) and cached in memory/projects/identity.json, so opening a project costs nothing.

Moving to the new layout happens by itself: the old path folder of the project is renamed to its git folder; when
both exist (memory written on another machine and merged by path, session_mirror.py), the old one's entries are merged
in and the old folder is kept as <key>.merged-<time> — nothing is deleted.
"""
import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path

GIT_SECONDS = 5
SEPARATOR = '\n§\n'
_lock = threading.Lock()
_cache = {}


def path_key(project):
    return hashlib.sha256(str(Path(project)).encode('utf-8')).hexdigest()[:16]


def _git(project, *args):
    try:
        out = subprocess.run(['git', '-C', str(project), *args], capture_output=True, text=True, timeout=GIT_SECONDS,
                             stdin=subprocess.DEVNULL, env=dict(os.environ, GIT_TERMINAL_PROMPT='0', LC_ALL='C'))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def git_identity(project):
    """'<root commit>:<path inside the repository>' or None (no git, no commits, git missing or too slow)."""
    top = _git(project, 'rev-parse', '--show-toplevel')
    if not top:
        return None
    roots = _git(project, 'rev-list', '--max-parents=0', 'HEAD')
    if not roots:
        return None
    root = sorted(roots.split())[0]
    try:
        inside = os.path.relpath(os.path.realpath(str(project)), os.path.realpath(top))
    except ValueError:
        inside = '.'
    return root + ':' + ('.' if inside in ('', '.') else inside.replace(os.sep, '/'))


def _index_path(projects):
    return Path(projects) / 'identity.json'


def _load_index(projects):
    try:
        data = json.loads(_index_path(projects).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_index(projects, data):
    path = _index_path(projects)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name('.identity-' + str(os.getpid()))
        temporary.write_text(json.dumps(data), encoding='utf-8')
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        pass


def identity(projects, project):
    """The cached identity of a path ('' when the folder has none)."""
    where = str(Path(project))
    cached = _cache.get((str(projects), where))
    if cached is not None:
        return cached
    index = _load_index(projects)
    if where in index:
        value = index[where] or ''
    else:
        found = git_identity(project) if Path(project).is_dir() else None
        value = found or ''
        if found:                       # only a real identity is kept: a folder may become a repository later
            index[where] = value
            _save_index(projects, index)
    _cache[(str(projects), where)] = value
    return value


def _same(a, b):
    try:
        return os.path.realpath(str(a)) == os.path.realpath(str(b))
    except (OSError, ValueError):
        return False


def _owned(target, project):
    """May `project` use the git memory folder `target`? Yes when it is new, already this folder's, or its owner is
    gone (the folder was renamed or moved). No when the owner still exists elsewhere: a copy or a second clone of the
    same repository is another project and keeps its own memory."""
    try:
        owner = (Path(target) / 'PROJECT').read_text(encoding='utf-8').strip()
    except OSError:
        return True
    return not owner or _same(owner, project) or not os.path.exists(owner)


def key(projects, project):
    found = identity(projects, project)
    if not found:
        return path_key(project)
    wanted = 'git-' + hashlib.sha256(found.encode('utf-8')).hexdigest()[:12]
    return wanted if _owned(Path(projects) / wanted, project) else path_key(project)


def _entries(path):
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return []
    return [entry.strip() for entry in text.split('§') if entry.strip()]


def _merge(source, target):
    have = _entries(target)
    seen = {entry.casefold() for entry in have}
    added = [entry for entry in _entries(source) if entry.casefold() not in seen]
    if added:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(SEPARATOR.join(have + added) + '\n', encoding='utf-8')
        os.chmod(target, 0o600)
    return len(added)


def memory_dir(projects, project):
    """The memory folder of a project, moving its old path-keyed folder to the git identity when needed."""
    projects = Path(projects)
    wanted = key(projects, project)
    target = projects / wanted
    if wanted.startswith('git-'):
        old = projects / path_key(project)
        with _lock:
            try:
                if old.is_dir() and not old.is_symlink():
                    if not target.exists():
                        old.rename(target)
                    else:
                        for name in ('MEMORY.md', 'ARCHIVE.md'):
                            _merge(old / name, target / name)
                        for name in ('incidents.jsonl', 'usage.json', 'MAP.json'):
                            if (old / name).is_file() and not (target / name).exists():
                                os.replace(old / name, target / name)
                        old.rename(projects / (old.name + '.merged-' + time.strftime('%Y%m%d-%H%M%S')))
            except OSError:
                pass
            # this folder owns the git memory now (it may have moved here): the PROJECT marker names it
            try:
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                marker = target / 'PROJECT'
                if not marker.exists() or not _same(marker.read_text(encoding='utf-8').strip(), project):
                    marker.write_text(str(Path(project)) + '\n', encoding='utf-8')
            except OSError:
                pass
    return target


def aliases(projects, project):
    """Every path this project has had (the same repository identity in the index), the current one first."""
    here = str(Path(project))
    found = identity(projects, project)
    if not found:
        return [here]
    # earlier paths that are gone (renamed or moved); a copy that still exists is another project
    others = [path for path, value in _load_index(projects).items()
              if value == found and path != here and not os.path.exists(path)]
    return [here] + sorted(others)
