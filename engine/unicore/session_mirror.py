""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path, PureWindowsPath

LEDGER = 'session-mirror.json'
BACKUPS = 'backups'
KEEP_BACKUPS = 5
TABLES = ('v2_messages', 'v2_events', 'v2_attempts', 'v2_actions')


# ------------------------------------------------------------------ small helpers

def _columns(db, schema, table):
    return [row[1] for row in db.execute(f'PRAGMA {schema}.table_info("{table}")')]


def _tree(db, schema, root_id):
    """The session and all its executors (children, grandchildren), root first."""
    ids, frontier = [root_id], [root_id]
    while frontier:
        marks = ','.join('?' * len(frontier))
        frontier = [row[0] for row in db.execute(
            f'SELECT id FROM {schema}.v2_sessions WHERE parent_id IN ({marks}) ORDER BY created_at, id', frontier)]
        ids += [ident for ident in frontier if ident not in ids]
    return ids


def digest(db, schema, ids) -> str:
    """What a session tree says: its messages, in order. Equal digests = the same conversation."""
    sha = hashlib.sha256()
    for ident in ids:
        sha.update(ident.encode() + b'\0')
        for (body,) in db.execute(f'SELECT body FROM {schema}.v2_messages WHERE session_id=? ORDER BY seq', (ident,)):
            sha.update((body if isinstance(body, str) else str(body)).encode('utf-8', 'replace') + b'\1')
    return sha.hexdigest()


def _ro(path) -> str:
    """A read-only SQLite URI that also works for C:\\… paths (file:///C:/…, percent-encoded)."""
    return Path(os.path.abspath(path)).as_uri() + '?mode=ro'


FULL_BACKUP_LIMIT = 512 * 1024 * 1024     # above this a merge keeps a journal of what it added, not a full copy


def _journal(target: Path, origin: str, entries: list) -> str | None:
    """<state>/backups/merge-*.json: which sessions a merge added or replaced (undo: delete those ids)."""
    if not entries:
        return None
    folder = target.parent / BACKUPS
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / ('merge-' + time.strftime('%Y%m%d-%H%M%S') + '-%d.json' % os.getpid())
        path.write_text(json.dumps({'origin': origin, 'sessions': entries}, ensure_ascii=False, indent=1), encoding='utf-8')
        old = sorted(folder.glob('merge-*.json'))
        for stale in old[:-50]:
            stale.unlink()
        return str(path)
    except OSError:
        return None


def backup(target: Path, folder: Path | None = None, size_limit: int | None = None) -> Path | None:
    """A consistent copy of `target` in <state>/backups (the newest KEEP_BACKUPS are kept). None when there is no
    store, or it is larger than `size_limit` (a merge then keeps its journal instead)."""
    if not target.is_file():
        return None
    if size_limit is not None and target.stat().st_size > size_limit:
        return None
    folder = folder or target.parent / BACKUPS
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    copy = folder / ('sessions-' + time.strftime('%Y%m%d-%H%M%S') + '-%d.sqlite3' % os.getpid())
    with sqlite3.connect(_ro(target), uri=True, timeout=30) as source, sqlite3.connect(copy) as dest:
        source.backup(dest)
    try:
        os.chmod(copy, 0o600)
    except OSError:
        pass
    old = sorted(folder.glob('sessions-*.sqlite3'))
    for stale in old[:-KEEP_BACKUPS]:
        try:
            stale.unlink()
        except OSError:
            pass
    return copy


def merge_from(source: Path, target: Path, **options) -> dict:
    """merge_db reading `source` where it lies (read-only, then as an immutable snapshot); a private copy only when
    neither opens (a \\\\wsl.localhost path from Windows) — no gigabytes copied on every start."""
    for mode in ('ro', 'immutable'):
        try:
            return merge_db(source, target, source_mode=mode, **options)
        except (sqlite3.Error, ValueError, OSError):
            continue
    copy = private_copy(source)
    try:
        return merge_db(copy, target, **options)
    finally:
        shutil.rmtree(copy.parent, ignore_errors=True)


def private_copy(source: Path) -> Path:
    """A read-only snapshot of another store in a private temporary folder (never a lock on the other side)."""
    folder = Path(tempfile.mkdtemp(prefix='unicore-mirror-'))
    os.chmod(folder, 0o700)
    copy = folder / 'other.sqlite3'
    try:
        with sqlite3.connect(_ro(source), uri=True, timeout=10) as src, sqlite3.connect(copy) as dest:
            src.backup(dest)
    except (sqlite3.Error, ValueError):
        # across the WSL boundary (\\\\wsl.localhost\\…) SQLite's own locks and URIs may not work: copy the file as it is
        shutil.copyfile(source, copy)
        with sqlite3.connect(copy) as db:
            db.execute('SELECT count(*) FROM v2_sessions').fetchone()
    return copy


# ------------------------------------------------------------------ the merge

def _marker(db, schema, ids):
    """A cheap fingerprint of a session tree (message count, last message, last update): when it is the one the
    ledger has, the tree did not change and its messages are not read again (29.11 audit: huge stores)."""
    marks = ','.join('?' * len(ids))
    count, last = db.execute(f'SELECT count(*), coalesce(max(seq), 0) FROM {schema}.v2_messages WHERE session_id IN ({marks})',
                             ids).fetchone()
    updated = db.execute(f'SELECT max(updated_at) FROM {schema}.v2_sessions WHERE id IN ({marks})', ids).fetchone()[0]
    return [count, last, str(updated)]


def merge_db(source: Path, target: Path, *, map_root=None, ledger: dict | None = None, origin: str = '',
             make_backup: bool = True, source_mode: str = 'plain') -> dict:
    """Pull the sessions of `source` into `target` (both v2 session stores; `target` must exist).

    ledger: {source_id: {'local': id, 'source': digest, 'local_digest': digest}} — updated in place.
    Returns {'added', 'updated', 'forked', 'same', 'backup'}: added/updated/forked count conversations (top-level)."""
    ledger = {} if ledger is None else ledger
    report = {'added': 0, 'updated': 0, 'forked': 0, 'same': 0, 'backup': None}
    if source_mode == 'plain':
        db = sqlite3.connect(target, timeout=30, isolation_level=None)
        attach = str(source)
    else:
        # read the other store where it lies, without copying it: read-only with its locks, or (across the
        # Windows/WSL boundary, where locks may not work) as an immutable snapshot
        db = sqlite3.connect(Path(os.path.abspath(target)).as_uri(), uri=True, timeout=30, isolation_level=None)
        attach = Path(os.path.abspath(source)).as_uri() + ('?mode=ro' if source_mode == 'ro' else '?mode=ro&immutable=1')
    try:
        db.execute('ATTACH DATABASE ? AS other', (attach,))
        for schema in ('main', 'other'):
            if db.execute(f'PRAGMA {schema}.user_version').fetchone()[0] != 2:
                raise RuntimeError('session database version is not 2')
        roots = [row[0] for row in db.execute(
            'SELECT id FROM other.v2_sessions WHERE parent_id IS NULL ORDER BY created_at, id')]
        plan = []
        for root in roots:
            tree = _tree(db, 'other', root)
            seen = ledger.get(root)
            marker = _marker(db, 'other', tree)
            if seen and seen.get('marker') == marker:
                report['same'] += 1                       # unchanged since the last pull: not read again
                continue
            theirs = digest(db, 'other', tree)
            if seen and seen.get('source') == theirs:
                seen['marker'] = marker
                report['same'] += 1
                continue
            if seen and db.execute('SELECT 1 FROM main.v2_sessions WHERE id=?', (seen['local'],)).fetchone():
                local_tree = _tree(db, 'main', seen['local'])
                if digest(db, 'main', local_tree) == seen.get('local_digest'):
                    plan.append(('update', root, tree, theirs, seen['local'], marker))      # grown there only
                else:
                    plan.append(('fork', root, tree, theirs, None, marker))                # continued on both sides
                continue
            mine = db.execute('SELECT 1 FROM main.v2_sessions WHERE id=?', (root,)).fetchone()
            if mine:
                if digest(db, 'main', _tree(db, 'main', root)) == theirs:
                    ledger[root] = {'local': root, 'source': theirs, 'local_digest': theirs, 'origin': origin, 'marker': marker}
                    report['same'] += 1
                    continue
                plan.append(('fork', root, tree, theirs, None, marker))                    # same id, other contents
                continue
            clash = any(db.execute('SELECT 1 FROM main.v2_sessions WHERE id=?', (ident,)).fetchone() for ident in tree)
            plan.append(('fork' if clash else 'add', root, tree, theirs, None, marker))
        if not plan:
            return report
        if make_backup:
            report['backup'] = backup(target, size_limit=FULL_BACKUP_LIMIT)
            report['backup'] = str(report['backup']) if report['backup'] else None
        db.execute('BEGIN IMMEDIATE')
        session_cols = _columns(db, 'other', 'v2_sessions')
        attempt_cols = _columns(db, 'other', 'v2_attempts')
        action_cols = [c for c in _columns(db, 'other', 'v2_actions') if c != 'seq']
        journal = []
        for kind, root, tree, theirs, local, marker in plan:
            if kind == 'update':
                old = _tree(db, 'main', local)
                marks = ','.join('?' * len(old))
                for table in TABLES:
                    db.execute(f'DELETE FROM main.{table} WHERE session_id IN ({marks})', old)
                db.execute(f'DELETE FROM main.v2_sessions WHERE id IN ({marks})', old)
                ids = {root: local}
                for ident in tree[1:]:
                    taken = db.execute('SELECT 1 FROM main.v2_sessions WHERE id=?', (ident,)).fetchone()
                    ids[ident] = uuid.uuid4().hex if taken else ident
            elif kind == 'fork':
                ids = {ident: uuid.uuid4().hex for ident in tree}
            else:
                ids = {ident: ident for ident in tree}
            for ident in tree:
                row = dict(zip(session_cols, db.execute(
                    f'SELECT {",".join(session_cols)} FROM other.v2_sessions WHERE id=?', (ident,)).fetchone()))
                row['id'] = ids[ident]
                if row.get('parent_id') is not None:
                    row['parent_id'] = ids.get(row['parent_id'], row['parent_id'])
                if map_root is not None and isinstance(row.get('root'), str):
                    row['root'] = map_root(row['root'])
                db.execute(f'INSERT INTO main.v2_sessions ({",".join(row)}) VALUES ({",".join("?" * len(row))})',
                           tuple(row.values()))
            for ident in tree:
                new = ids[ident]
                seqs = {}
                for seq, body in db.execute('SELECT seq, body FROM other.v2_messages WHERE session_id=? ORDER BY seq',
                                            (ident,)).fetchall():
                    seqs[seq] = db.execute('INSERT INTO main.v2_messages (session_id, body) VALUES (?, ?)',
                                           (new, body)).lastrowid
                db.execute('INSERT INTO main.v2_events (session_id, kind, payload, created_at) '
                           'SELECT ?, kind, payload, created_at FROM other.v2_events WHERE session_id=? ORDER BY seq',
                           (new, ident))
                for values in db.execute(f'SELECT {",".join(attempt_cols)} FROM other.v2_attempts WHERE session_id=?',
                                         (ident,)).fetchall():
                    row = dict(zip(attempt_cols, values), session_id=new)
                    db.execute(f'INSERT INTO main.v2_attempts ({",".join(row)}) VALUES ({",".join("?" * len(row))})',
                               tuple(row.values()))
                for values in db.execute(f'SELECT {",".join(action_cols)} FROM other.v2_actions WHERE session_id=? ORDER BY seq',
                                         (ident,)).fetchall():
                    row = dict(zip(action_cols, values), session_id=new)
                    if row.get('message_seq') is not None:
                        row['message_seq'] = seqs.get(row['message_seq'])
                    if new != ident or db.execute('SELECT 1 FROM main.v2_actions WHERE action_id=?',
                                                  (row['action_id'],)).fetchone():
                        row['action_id'] = uuid.uuid4().hex          # an action id is unique in the whole store
                    db.execute(f'INSERT INTO main.v2_actions ({",".join(row)}) VALUES ({",".join("?" * len(row))})',
                               tuple(row.values()))
            if kind == 'fork' and origin:
                db.execute("INSERT INTO main.v2_events (session_id, kind, payload, created_at) VALUES (?,?,?,?)",
                           (ids[root], 'mirror.copied', json.dumps({'from': origin, 'source_id': root}),
                            time.strftime('%Y-%m-%dT%H:%M:%S')))
            local_digest = digest(db, 'main', [ids[ident] for ident in tree])
            ledger[root] = {'local': ids[root], 'source': theirs, 'local_digest': local_digest, 'origin': origin, 'marker': marker}
            journal.append({'kind': kind, 'source_id': root, 'local_ids': [ids[ident] for ident in tree]})
            report[{'add': 'added', 'update': 'updated', 'fork': 'forked'}[kind]] += 1
        db.execute('COMMIT')
        report['journal'] = _journal(target, origin, journal)
        return report
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


# ------------------------------------------------------------------ the other side (Windows ⇄ WSL)

def in_wsl() -> bool:
    if sys.platform == 'win32':
        return False
    if os.environ.get('WSL_DISTRO_NAME'):
        return True
    try:
        return 'microsoft' in Path('/proc/version').read_text(encoding='utf-8', errors='replace').lower()
    except OSError:
        return False


def windows_to_wsl(path: str) -> str:
    """C:\\Users\\me\\proj -> /mnt/c/Users/me/proj; other spellings stay as they are."""
    match = re.fullmatch(r'([A-Za-z]):[\\/](.*)', path or '')
    if not match:
        return path
    rest = match.group(2).replace('\\', '/').rstrip('/')
    return '/mnt/' + match.group(1).lower() + ('/' + rest if rest else '')


def wsl_to_windows(path: str, distro: str = '') -> str:
    """/mnt/c/Users/me/proj -> C:\\Users\\me\\proj; /home/me/p -> \\\\wsl.localhost\\<distro>\\home\\me\\p."""
    match = re.fullmatch(r'/mnt/([a-zA-Z])(/.*)?', path or '')
    if match:
        return match.group(1).upper() + ':\\' + (match.group(2) or '').lstrip('/').replace('/', '\\')
    if path.startswith('/') and distro:
        return '\\\\wsl.localhost\\' + distro + path.replace('/', '\\')
    return path


def _run(argv, timeout):
    try:
        done = subprocess.run(argv, capture_output=True, timeout=timeout, cwd='/mnt/c' if os.path.isdir('/mnt/c') else None)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return done.stdout.decode('utf-8', 'replace').replace('\x00', '').strip() if done.returncode == 0 else ''


def find_other(state_dir: Path, ledger: dict) -> dict | None:
    """{'kind': 'windows'|'wsl', 'state': path, 'distro': name} of the other side's [unicore] state, or None."""
    cached = ledger.get('other')
    stale = (isinstance(cached, dict) and cached.get('kind') == 'windows'
             and '/appdata/roaming/' in str(cached.get('state', '')).lower())       # before R4.3.86, see below
    if isinstance(cached, dict) and cached.get('state') and Path(cached['state']).is_dir() and not stale:
        return cached
    other = None
    if in_wsl():
        # in %APPDATA%\\unicore before: the new one when it is there.
        candidates = []
        for variable, tail in (('USERPROFILE', '/.local/share/unicore/state'), ('APPDATA', '/unicore/state')):
            part = (_run(['cmd.exe', '/d', '/c', 'echo %' + variable + '%'], 15) or '').strip()
            if re.fullmatch(r'[A-Za-z]:\\.+', part):
                candidates.append(windows_to_wsl(part) + tail)
        existing = [path for path in candidates if Path(path).is_dir()]
        if existing:
            other = {'kind': 'windows', 'state': existing[0], 'distro': os.environ.get('WSL_DISTRO_NAME', '')}
    elif sys.platform == 'win32':
        line = _run(['wsl.exe', '-e', 'sh', '-c', 'printf "%s|%s|%s" "$WSL_DISTRO_NAME" "$HOME" "${XDG_DATA_HOME:-}"'], 30)
        parts = line.split('|')
        if len(parts) == 3 and parts[0] and parts[1].startswith('/'):
            data = parts[2] or parts[1] + '/.local/share'
            other = {'kind': 'wsl', 'state': wsl_to_windows(data + '/unicore/state', parts[0]), 'distro': parts[0]}
    if other and Path(other['state']).is_dir() and os.path.realpath(other['state']) != os.path.realpath(str(state_dir)):
        ledger['other'] = other
        return other
    return None


def _stamp(path: Path):
    try:
        info = path.stat()
        return [info.st_size, int(info.st_mtime)]
    except OSError:
        return None


def _ledger(state_dir: Path) -> dict:
    try:
        data = json.loads((state_dir / LEDGER).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_ledger(state_dir: Path, data: dict) -> None:
    target = state_dir / LEDGER
    temporary = target.with_name(LEDGER + '.%d.tmp' % os.getpid())
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, target)


def _merge_entries(source: Path, target: Path, limit: int) -> int:
    if not source.is_file():
        return 0
    def entries(path):
        try:
            text = path.read_text(encoding='utf-8')
        except OSError:
            return []
        return [' '.join(part.split()) for part in text.split('§') if part.strip()]
    mine, added = entries(target), 0
    seen = {entry.casefold() for entry in mine}
    for entry in entries(source):
        if entry.casefold() not in seen and len('\n§\n'.join(mine + [entry])) <= limit:
            mine.append(entry)
            seen.add(entry.casefold())
            added += 1
    if added:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = target.with_name(target.name + '.mirror')
        temporary.write_text('\n§\n'.join(mine) + '\n', encoding='utf-8')
        os.replace(temporary, target)
    return added


def _merge_lessons(source: Path, target: Path, map_root) -> int:
    """Lessons learned from the person's corrections (learning.py), the project folder translated; a lesson that
    exists, or an active one with the same key in the same project, is kept as it is."""
    from .learning import LessonStore
    copy = private_copy_any(source)
    try:
        with LessonStore(target):
            pass
        added = 0
        with sqlite3.connect(copy) as src, sqlite3.connect(target, timeout=30) as dst:
            columns = [row[1] for row in src.execute('PRAGMA table_info(lessons)')]
            if 'project' not in columns:
                return 0
            for values in src.execute(f'SELECT {",".join(columns)} FROM lessons').fetchall():
                row = dict(zip(columns, values))
                row['project'] = map_root(row['project'])
                try:
                    added += dst.execute(f'INSERT OR IGNORE INTO lessons ({",".join(row)}) VALUES ({",".join("?" * len(row))})',
                                         tuple(row.values())).rowcount
                except sqlite3.Error:
                    continue
        return added
    finally:
        shutil.rmtree(copy.parent, ignore_errors=True)


def private_copy_any(source: Path) -> Path:
    folder = Path(tempfile.mkdtemp(prefix='unicore-mirror-'))
    os.chmod(folder, 0o700)
    copy = folder / source.name
    try:
        with sqlite3.connect(_ro(source), uri=True, timeout=10) as src, sqlite3.connect(copy) as dest:
            src.backup(dest)
    except (sqlite3.Error, ValueError):
        shutil.copyfile(source, copy)
    return copy


def merge_extras(there, state_dir, *, map_root=None, ledger: dict | None = None) -> dict:
    """Everything of another [unicore] state but its sessions, merged into this one (never overwriting): memory about
    the person and per project (entry by entry, archives too; the project folder translated), the agent's own rules,
    the model of the person (when this side has none), skills, the folder list, and the per-session artifacts of the
    sessions that were pulled (an office session's binding lives there)."""
    from .memory import ARCHIVE_LIMIT, PROJECT_LIMIT, USER_LIMIT
    from . import folders
    there, state_dir = Path(there), Path(state_dir)
    map_root = map_root or (lambda path: path)
    report = {'memory': 0, 'skills': 0, 'folders': 0, 'rules': 0, 'artifacts': 0, 'lessons': 0}
    report['memory'] += _merge_entries(there / 'memory' / 'USER.md', state_dir / 'memory' / 'USER.md', USER_LIMIT)
    report['memory'] += _merge_entries(there / 'memory' / 'USER.archive.md', state_dir / 'memory' / 'USER.archive.md', ARCHIVE_LIMIT)
    model = there / 'memory' / 'user_model.json'
    if model.is_file() and not model.is_symlink() and not (state_dir / 'memory' / 'user_model.json').exists():
        (state_dir / 'memory').mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(model, state_dir / 'memory' / 'user_model.json')
    projects = there / 'memory' / 'projects'
    for folder in sorted(projects.iterdir()) if projects.is_dir() else ():
        if not folder.is_dir() or folder.is_symlink() or (folder / '.moved').exists():
            continue
        try:
            path = (folder / 'PROJECT').read_text(encoding='utf-8').strip()
        except OSError:
            path = ''
        if path:
            local = map_root(path)
            key = hashlib.sha256(str(Path(local)).encode('utf-8')).hexdigest()[:16]
        else:
            local, key = '', folder.name                 # no marker: the same key on both sides
        target_dir = state_dir / 'memory' / 'projects' / key
        added = _merge_entries(folder / 'MEMORY.md', target_dir / 'MEMORY.md', PROJECT_LIMIT)
        added += _merge_entries(folder / 'ARCHIVE.md', target_dir / 'ARCHIVE.md', ARCHIVE_LIMIT)
        incidents = folder / 'incidents.jsonl'
        if incidents.is_file() and not (target_dir / 'incidents.jsonl').exists():
            target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(incidents, target_dir / 'incidents.jsonl')     # mistakes and corrections of that project
        if local and target_dir.is_dir() and not (target_dir / 'PROJECT').exists():
            (target_dir / 'PROJECT').write_text(local + '\n', encoding='utf-8')
        report['memory'] += added
    try:
        from .self_rules import RULES_LIMIT
    except ImportError:
        RULES_LIMIT = 1500
    report['rules'] = _merge_entries(there / 'self' / 'RULES.md', state_dir / 'self' / 'RULES.md', RULES_LIMIT)
    skills = there / 'skills'
    for skill in sorted(skills.iterdir()) if skills.is_dir() else ():
        destination = state_dir / 'skills' / skill.name
        if skill.is_dir() and not skill.is_symlink() and not destination.exists():
            shutil.copytree(skill, destination, symlinks=False)
            report['skills'] += 1
    known = {item['path'] for item in folders.read(state_dir)}
    for item in reversed(folders.read(there)):
        path = map_root(item['path'])
        if path not in known and os.path.isdir(path):
            items = folders.read(state_dir) + [dict(item, path=path)]
            record = folders._data(state_dir)
            record.update(version=1, folders=sorted(items, key=lambda i: -(i.get('at') or 0))[:folders.KEEP])
            folders._write(state_dir, record)
            known.add(path)
            report['folders'] += 1
    lessons = there / 'lessons.sqlite3'
    if lessons.is_file() and not lessons.is_symlink():
        report['lessons'] = _merge_lessons(lessons, state_dir / 'lessons.sqlite3', map_root)
    artifacts = there / 'artifacts'
    moved = {source: info.get('local') for source, info in (ledger or {}).items() if isinstance(info, dict)}
    for folder in sorted(artifacts.iterdir()) if artifacts.is_dir() else ():
        if not folder.is_dir() or folder.is_symlink() or folder.name not in moved:
            continue
        destination = state_dir / 'artifacts' / str(moved[folder.name])
        if not destination.exists():
            shutil.copytree(folder, destination, symlinks=False)
            report['artifacts'] += 1
    return report


def pull_other(state_dir, *, other: dict | None = None) -> dict:
    """Pull the other side's sessions, memory, skills and folders into this state. Never raises for the other side
    being absent; returns a report for /storage and the start notice."""
    state_dir = Path(state_dir)
    report = {'other': None, 'sessions': {}, 'memory': 0, 'skills': 0, 'folders': 0, 'error': '', 'at': int(time.time())}
    if os.environ.get('UNICORE_MIRROR') == '0':
        report['error'] = 'выключено (UNICORE_MIRROR=0)'
        return report
    data = _ledger(state_dir)
    other = other or find_other(state_dir, data)
    if other is None:
        report['error'] = 'другая сторона (Windows/WSL) не найдена'
        data['last'] = report
        _try_save(state_dir, data)
        return report
    report['other'] = other
    there = Path(other['state'])
    if other['kind'] == 'windows':
        from .path_case import canonical_text
        map_root = lambda path: canonical_text(windows_to_wsl(path))
    else:
        distro = other.get('distro', '')
        map_root = lambda path: wsl_to_windows(path, distro)
    try:
        source = there / 'sessions.sqlite3'
        target = state_dir / 'sessions.sqlite3'
        ledger = data.setdefault('sessions', {}).setdefault(other['kind'], {})
        stamp = _stamp(source)
        stamps = data.setdefault('stamps', {})
        if source.is_file() and stamps.get(str(source)) == stamp and target.is_file():
            report['sessions'] = {'added': 0, 'updated': 0, 'forked': 0, 'same': 0, 'unchanged': True}
        elif source.is_file():
            if not target.is_file():
                from .sessions import SessionStore
                with SessionStore(target):
                    pass
            report['sessions'] = merge_from(source, target, map_root=map_root, ledger=ledger,
                                            origin='[unicore] ' + ('Windows' if other['kind'] == 'windows' else 'WSL'))
            stamps[str(source)] = stamp
        extras = merge_extras(there, state_dir, map_root=map_root, ledger=ledger)
        for key in ('memory', 'skills', 'folders'):
            report[key] += extras[key]
    except Exception as exc:  # noqa: BLE001 - this store is unchanged (one transaction); retried at the next start
        report['error'] = (type(exc).__name__ + ': ' + str(exc))[:300]
    data['last'] = report
    _try_save(state_dir, data)
    return report


def _try_save(state_dir, data):
    try:
        _save_ledger(Path(state_dir), data)
    except OSError:
        pass


def legacy_stores(state_dir: Path) -> list[Path]:
    """Older places [unicore] kept sessions in, on this side: R4.3.38's mistaken shared state, the state folders of
    unpacked releases (unicore-R*/state, before R4.0), Windows' %LOCALAPPDATA%\\Unicore\\state."""
    found = []
    if sys.platform == 'win32':
        local = os.environ.get('LOCALAPPDATA')
        if local:
            found.append(Path(local) / 'Unicore' / 'state')
    else:
        found.append(Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'unicore')
    here = Path(__file__).resolve()
    for root in here.parents:
        if (root / 'app' / 'launch.py').is_file():
            try:
                found += [folder / 'state' for folder in root.parent.iterdir()
                          if folder.name.startswith('unicore-R') and (folder / 'app' / 'launch.py').is_file()]
            except OSError:
                pass
            break
    mine = os.path.realpath(str(state_dir))
    return [path for path in found if (path / 'sessions.sqlite3').is_file() and os.path.realpath(str(path)) != mine]


def pull_legacy(state_dir) -> dict:
    """Sessions of the older stores on this side, pulled like the other side's (same-id copies kept apart)."""
    state_dir = Path(state_dir)
    data = _ledger(state_dir)
    report = {'stores': [], 'added': 0, 'updated': 0, 'forked': 0, 'error': ''}
    target = state_dir / 'sessions.sqlite3'
    if os.environ.get('UNICORE_MIRROR') == '0' or not target.is_file():
        return report
    stamps = data.setdefault('stamps', {})
    for store in legacy_stores(state_dir):
        stamp = _stamp(store / 'sessions.sqlite3')
        if stamps.get(str(store / 'sessions.sqlite3')) == stamp:
            continue                                   # unchanged since it was pulled
        try:
            ledger = data.setdefault('legacy', {}).setdefault(str(store), {})
            result = merge_from(store / 'sessions.sqlite3', target, ledger=ledger, origin=str(store))
            stamps[str(store / 'sessions.sqlite3')] = stamp
            report['stores'].append({'path': str(store), **{k: result[k] for k in ('added', 'updated', 'forked', 'same')}})
            for key in ('added', 'updated', 'forked'):
                report[key] += result[key]
        except Exception as exc:  # noqa: BLE001 - one unreadable old store does not stop the others
            report['error'] = (str(store) + ': ' + type(exc).__name__ + ': ' + str(exc))[:300]
    if report['stores'] or report['error']:
        data['legacy_last'] = report
    _try_save(state_dir, data)
    return report


def normalize_roots(state_dir) -> dict:
    """One spelling per project folder in what is already stored (path_case): session roots, project memory, the
    folder list. «…/documents/cybersec» and «…/Documents/cybersec» become one project; a store gets a backup first;
    an old memory folder is merged into the canonical one and marked, never deleted."""
    from .path_case import canonical_text
    from .memory import ARCHIVE_LIMIT, PROJECT_LIMIT
    from . import folders
    state_dir = Path(state_dir)
    report = {'sessions': 0, 'memory': 0, 'folders': 0, 'backup': None}
    if sys.platform == 'win32' or os.environ.get('UNICORE_MIRROR') == '0':
        return report
    target = state_dir / 'sessions.sqlite3'
    if target.is_file():
        with sqlite3.connect(_ro(target), uri=True, timeout=30) as db:
            roots = [row[0] for row in db.execute('SELECT DISTINCT root FROM v2_sessions')]
        changes = {}
        for root in roots:
            fixed = canonical_text(root)
            if fixed != root and os.path.isdir(fixed):
                changes[root] = fixed
        if changes:
            saved = backup(target, size_limit=FULL_BACKUP_LIMIT)
            report['backup'] = str(saved) if saved else None
            db = sqlite3.connect(target, timeout=30)
            try:
                with db:
                    moved = [{'id': row[0], 'root': row[1]} for old in changes
                             for row in db.execute('SELECT id, root FROM v2_sessions WHERE root=?', (old,))]
                    for old, new in changes.items():
                        report['sessions'] += db.execute('UPDATE v2_sessions SET root=? WHERE root=?', (new, old)).rowcount
            finally:
                db.close()
            report['journal'] = _journal(target, 'normalize_roots (old roots)', moved)
            try:
                (state_dir / 'session_index.sqlite3').unlink()      # a cache keyed by folder: rebuilt on the next search
            except OSError:
                pass
    projects = state_dir / 'memory' / 'projects'
    for folder in sorted(projects.iterdir()) if projects.is_dir() else ():
        try:
            path = (folder / 'PROJECT').read_text(encoding='utf-8').strip()
        except OSError:
            continue
        fixed = canonical_text(path)
        if fixed == path or (folder / '.moved').exists() or not os.path.isdir(fixed):
            continue
        key = hashlib.sha256(str(Path(fixed)).encode('utf-8')).hexdigest()[:16]
        if key == folder.name:
            continue
        destination = projects / key
        report['memory'] += _merge_entries(folder / 'MEMORY.md', destination / 'MEMORY.md', PROJECT_LIMIT)
        report['memory'] += _merge_entries(folder / 'ARCHIVE.md', destination / 'ARCHIVE.md', ARCHIVE_LIMIT)
        if destination.is_dir() and not (destination / 'PROJECT').exists():
            (destination / 'PROJECT').write_text(fixed + '\n', encoding='utf-8')
        (folder / '.moved').write_text(fixed + '\n', encoding='utf-8')
    data = folders._data(state_dir)
    items, seen, changed = [], set(), False
    for item in folders.read(state_dir):
        fixed = canonical_text(item['path'])
        if fixed != item['path']:
            changed = True
        if fixed in seen:
            changed = True
            continue
        seen.add(fixed)
        items.append(dict(item, path=fixed))
    slots = [canonical_text(slot) for slot in data.get('slots') or () if isinstance(slot, str)]
    slots = [slot for index, slot in enumerate(slots) if slot not in slots[:index]]
    if changed or slots != (data.get('slots') or []):
        data.update(version=1, folders=items, slots=slots)
        try:
            folders._write(state_dir, data)
            report['folders'] = 1
        except OSError:
            pass
    return report


def summary(report: dict) -> str:
    """One line for the start notice, or '' when nothing came in."""
    sessions = report.get('sessions') or {}
    parts = []
    if sessions.get('added') or sessions.get('updated'):
        parts.append('сессий: %d' % (sessions.get('added', 0) + sessions.get('updated', 0)))
    if sessions.get('forked'):
        parts.append('отдельными копиями (разное содержимое): %d' % sessions['forked'])
    if report.get('memory'):
        parts.append('записей памяти: %d' % report['memory'])
    if report.get('skills'):
        parts.append('скиллов: %d' % report['skills'])
    if not parts:
        return ''
    side = 'Windows' if (report.get('other') or {}).get('kind') == 'windows' else 'WSL'
    return 'Подтянуто из [unicore] в ' + side + ': ' + ', '.join(parts) + '. /storage — подробности.'
