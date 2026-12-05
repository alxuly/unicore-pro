"""A daily copy of what [unicore] keeps about you: sessions, memory, skills, rules, settings.

Once a day, when a session starts, the state folder's own data is copied to `<state>/backups/state/<date-time>/`:
the session journal and the other databases through SQLite's backup (a consistent copy while it is in use),
memory/, skills/, self/RULES.md and the small settings files. The newest KEEP copies stay. Not copied: project
snapshots (they live next to these copies), artifacts and logs (they can be large and are rebuilt), and the
memory's own backups (self/backups).

Restore — only while [unicore] is closed (every session's lease is checked):
    unicore backup list
    unicore backup restore <name>
The present state is first copied aside (`…-перед-восстановлением`), so a restore can be undone the same way.
"""
import os
import shutil
import sqlite3
from contextlib import closing
import time
from pathlib import Path

KEEP = 7
EVERY = 24 * 3600
DATABASES = ('sessions.sqlite3', 'lessons.sqlite3', 'review.sqlite3')
FOLDERS = ('memory', 'skills')
FILES = ('self/RULES.md', 'model-windows.json', 'terminal-theme.json', 'hooks.json', 'compact.json', 'permissions.json')
MAX_DATABASE = 2 * 1024 ** 3


def root(state_dir):
    return Path(state_dir) / 'backups' / 'state'


def _private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def backups(state_dir):
    """[(name, when, bytes)], newest first."""
    rows = []
    folder = root(state_dir)
    if not folder.is_dir():
        return rows
    for item in folder.iterdir():
        if item.is_dir() and (item / 'DONE').is_file():
            size = sum(path.stat().st_size for path in item.rglob('*') if path.is_file())
            rows.append((item.name, item.stat().st_mtime, size))
    return sorted(rows, key=lambda row: row[1], reverse=True)


def make(state_dir, label=''):
    """Copy the state now. Returns the backup's folder."""
    state = Path(state_dir)
    name = time.strftime('%Y%m%d-%H%M%S') + (('-' + label) if label else '')
    target = _private(root(state)) / name
    partial = target.with_name('.' + name + '.partial')
    shutil.rmtree(partial, ignore_errors=True)
    _private(partial)
    for database in DATABASES:
        source = state / database
        if not source.is_file() or source.stat().st_size > MAX_DATABASE:
            continue
        # closing(): «with connection» only commits. An open handle inside the folder makes Windows refuse to rename
        # it — the daily copy never finished there (found by the Windows run of the tests, 24.11).
        with closing(sqlite3.connect('file:' + str(source) + '?mode=ro', uri=True, timeout=10)) as reader, \
                closing(sqlite3.connect(str(partial / database))) as writer:
            reader.backup(writer)
        os.chmod(partial / database, 0o600)
    for folder in FOLDERS:
        if (state / folder).is_dir():
            shutil.copytree(state / folder, partial / folder, symlinks=False,
                            ignore=shutil.ignore_patterns('backups', '.lock', '.trash', '*.tmp'))
    for name_ in FILES:
        if (state / name_).is_file():
            (partial / name_).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(state / name_, partial / name_)
    (partial / 'DONE').write_text(time.strftime('%Y-%m-%d %H:%M:%S') + '\n', encoding='utf-8')
    os.replace(partial, target)
    for old, _, _ in backups(state)[KEEP:]:
        if not old.endswith('перед-восстановлением'):
            shutil.rmtree(root(state) / old, ignore_errors=True)
    return target


def daily(state_dir):
    """The copy of the day, when the newest is older than a day. Never raises (returns None or the folder)."""
    try:
        rows = backups(state_dir)
        if rows and time.time() - rows[0][1] < EVERY:
            return None
        return make(state_dir)
    except Exception:  # noqa: BLE001 - a backup must not stop a session
        return None


def live_sessions(state_dir):
    """Session ids whose lease is held right now (a running [unicore])."""
    from . import platform_compat
    folder = Path(state_dir) / 'sessions.sqlite3.leases'
    busy = []
    if not folder.is_dir():
        return busy
    for lock in folder.glob('*.lock'):
        try:
            descriptor = os.open(str(lock), os.O_RDWR)
        except OSError:
            continue
        try:
            platform_compat.lock(descriptor, exclusive=True, blocking=False)
            platform_compat.unlock(descriptor)
        except OSError:
            busy.append(lock.stem)
        finally:
            os.close(descriptor)
    return busy


def restore(state_dir, name):
    """Put backup `name` in place of the present state (copied aside first). Returns the aside folder."""
    state = Path(state_dir)
    source = root(state) / name
    if '/' in name or '\\' in name or name.startswith('.') or not (source / 'DONE').is_file():
        raise ValueError('нет такой копии: ' + name)
    if live_sessions(state):
        raise ValueError('Unicore сейчас открыт: закройте все его окна и повторите')
    aside = make(state, 'перед-восстановлением')
    for database in DATABASES:
        for suffix in ('', '-wal', '-shm'):
            try:
                (state / (database + suffix)).unlink()
            except FileNotFoundError:
                pass
        if (source / database).is_file():
            shutil.copy2(source / database, state / database)
    for folder in FOLDERS:
        shutil.rmtree(state / folder, ignore_errors=True)
        if (source / folder).is_dir():
            shutil.copytree(source / folder, state / folder)
    for name_ in FILES:
        if (source / name_).is_file():
            (state / name_).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name_, state / name_)
    return aside


def cli(state_dir, words):
    """`unicore backup list | make | restore NAME`."""
    action = words[0] if words else 'list'
    if action == 'list':
        rows = backups(state_dir)
        if not rows:
            print('Копий состояния пока нет. Сделать: unicore backup make')
        for name, when, size in rows:
            print('%-40s %s  %.1f МБ' % (name, time.strftime('%Y-%m-%d %H:%M', time.localtime(when)), size / 1024 ** 2))
        print('Папка: ' + str(root(state_dir)))
        return 0
    if action == 'make':
        print('Копия: ' + str(make(state_dir, 'вручную')))
        return 0
    if action == 'restore' and len(words) == 2:
        try:
            aside = restore(state_dir, words[1])
        except (ValueError, OSError) as exc:
            print('Не восстановлено: ' + str(exc))
            return 1
        print('Восстановлено из ' + words[1] + '. Прежнее состояние сохранено: ' + aside.name)
        return 0
    print('unicore backup list | make | restore <имя>')
    return 2
