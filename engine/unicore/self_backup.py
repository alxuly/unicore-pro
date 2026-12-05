"""A backup before every self-improvement, and a rollback for the person.

Everything the agent may change about itself lives in the state directory: memory/ (USER.md, project MEMORY.md
files, user_model.json), skills/ (its own procedures) and self/RULES.md (its operating rules). Before each write by
the memory, skill_manage, self_rules or user_model_update tool — in the turn or in the background review — the
current state of these is copied into state/self/backups/<id>/ (one folder per change, the newest MAX_BACKUPS kept;
an unchanged state reuses the previous backup instead of a copy). The person sees the id in the notice and rolls
back with /self rollback [id]; the rollback itself first takes a backup, so it can be undone the same way.

The source code of [unicore] is not part of this: the agent never edits it (self_rules.propose writes proposals).
"""
import hashlib
import json
import os
import shutil
import time
from pathlib import Path

MAX_BACKUPS = 50
MAX_BYTES = 20 * 1024 * 1024         # a state bigger than this is not copied (the write still happens)
WRITE_TOOLS = frozenset(('memory', 'skill_manage', 'self_rules', 'user_model_update'))
_SKIP_NAMES = frozenset(('.lock', '.trash', 'backups'))
_LABELS = {'memory': 'память', 'skill_manage': 'скилл', 'self_rules': 'свои правила', 'user_model_update': 'модель пользователя',
           'rollback': 'перед откатом'}


def _private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError('unsafe backup directory: ' + str(path))
    os.chmod(path, 0o700)
    return path


class SelfBackups:
    def __init__(self, state_dir):
        self.state = Path(state_dir)
        self.root = self.state / 'self' / 'backups'
        self.last_id = None

    # ------------------------------------------------------------------ what is backed up
    def _sources(self):
        """(relative name, path) of the self-improvement stores that exist now."""
        found = []
        for name in ('memory', 'skills'):
            path = self.state / name
            if path.is_dir() and not path.is_symlink():
                found.append((name, path))
        rules = self.state / 'self' / 'RULES.md'
        if rules.is_file() and not rules.is_symlink():
            found.append(('self/RULES.md', rules))
        return found

    def _files(self):
        """Sorted (relative path, absolute path) of every regular file to copy."""
        files = []
        for name, path in self._sources():
            if path.is_file():
                files.append((name, path))
                continue
            for folder, dirs, names in os.walk(path, followlinks=False):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_NAMES and not os.path.islink(os.path.join(folder, d)))
                for item in sorted(names):
                    full = Path(folder) / item
                    if item in _SKIP_NAMES or item.startswith('.') or full.is_symlink() or not full.is_file():
                        continue
                    files.append((str(Path(name) / full.relative_to(path)), full))
        return files

    def _digest(self, files):
        digest = hashlib.sha256()
        for relative, path in files:
            digest.update(relative.encode('utf-8') + b'\0')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()

    # ------------------------------------------------------------------ backups
    def entries(self):
        """Newest last: dicts with id, t, tool, reason, files."""
        if not self.root.is_dir():
            return []
        rows = []
        for folder in sorted(self.root.iterdir()):
            manifest = folder / 'manifest.json'
            if folder.is_symlink() or not manifest.is_file():
                continue
            try:
                row = json.loads(manifest.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if isinstance(row, dict):
                rows.append(dict(row, id=folder.name))
        return rows

    def snapshot(self, tool, reason=''):
        """Copy the current state before a self-change. Returns the backup id (or None when nothing to save)."""
        files = self._files()
        if sum(path.stat().st_size for _, path in files) > MAX_BYTES:
            return None
        digest = self._digest(files)
        previous = self.entries()
        if previous and previous[-1].get('digest') == digest:
            self.last_id = previous[-1]['id']        # nothing changed since the last backup: reuse it
            return self.last_id
        _private(self.root)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        backup_id = stamp
        counter = 1
        while (self.root / backup_id).exists():
            counter += 1
            backup_id = stamp + '-' + str(counter)
        temporary = _private(self.root / ('.' + backup_id + '.part'))
        for relative, path in files:
            target = temporary / 'data' / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            os.chmod(target, 0o600)
        manifest = {'t': int(time.time()), 'tool': tool, 'reason': ' '.join(str(reason).split())[:200],
                    'files': len(files), 'digest': digest}
        (temporary / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        os.replace(temporary, self.root / backup_id)
        self._prune()
        self.last_id = backup_id
        return backup_id

    def _prune(self):
        rows = self.entries()
        for row in rows[:-MAX_BACKUPS]:
            shutil.rmtree(self.root / row['id'], ignore_errors=True)

    def restore(self, backup_id=None):
        """Put a backup back (the newest when no id). Returns a line for the person."""
        rows = self.entries()
        if not rows:
            return 'Бэкапов самоулучшений пока нет: агент ещё ничего в себе не менял.'
        if backup_id:
            matches = [row for row in rows if row['id'] == backup_id or row['id'].startswith(backup_id)]
            if len(matches) != 1:
                return 'Нет такого бэкапа: ' + backup_id + '. Список: /self backups'
            row = matches[0]
        else:
            row = rows[-1]
        source = self.root / row['id'] / 'data'
        before = self.snapshot('rollback', 'перед откатом к ' + row['id'])
        for name in ('memory', 'skills'):
            target = self.state / name
            saved = source / name
            if target.is_dir() and not target.is_symlink():
                for child in list(target.iterdir()):
                    if child.name in _SKIP_NAMES or child.name.startswith('.'):
                        continue
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
            if saved.is_dir():
                _private(target)
                for folder, dirs, names in os.walk(saved):
                    for item in names:
                        full = Path(folder) / item
                        out = target / full.relative_to(saved)
                        out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        shutil.copyfile(full, out)
                        os.chmod(out, 0o600)
        rules = self.state / 'self' / 'RULES.md'
        saved_rules = source / 'self' / 'RULES.md'
        if saved_rules.is_file():
            _private(rules.parent)
            shutil.copyfile(saved_rules, rules)
            os.chmod(rules, 0o600)
        elif rules.is_file() and not rules.is_symlink():
            rules.unlink()
        return ('Откат выполнен: память, скиллы и свои правила агента — как в бэкапе ' + row['id'] + ' (' + describe(row) + '). '
                'Действует со следующей сессии. Передумали — /self rollback ' + (before or '') + '.').replace(' .', '.')

    def data_dir(self, backup_id):
        """The saved files of one backup (state layout: memory/, skills/, self/RULES.md), or None."""
        if not backup_id or '/' in str(backup_id) or str(backup_id).startswith('.'):
            return None
        folder = self.root / str(backup_id)
        if folder.is_symlink() or not (folder / 'manifest.json').is_file():
            return None
        return folder / 'data'

    def restore_parts(self, backup_id, parts, reason=''):
        """Put back only some parts of a backup: 'self/RULES.md' and/or 'skills/<name>' (self_measure.py rolls
        back one measured change this way and leaves other learning alone). A part missing from the backup is
        removed. A backup of the current state is taken first; returns its id (the way back)."""
        source = self.data_dir(backup_id)
        if source is None:
            raise ValueError('no such backup: ' + str(backup_id))
        allowed = [part for part in parts if part == 'self/RULES.md'
                   or (part.startswith('skills/') and part.count('/') == 1 and not part.endswith(('/', '.'))
                       and not part.split('/')[1].startswith('.'))]
        if not allowed:
            return None
        before = self.snapshot('rollback', reason or ('перед откатом к ' + str(backup_id)))
        for part in allowed:
            saved, live = source / part, self.state / part
            if live.is_symlink():
                raise OSError('unsafe path: ' + str(live))
            if part == 'self/RULES.md':
                if saved.is_file():
                    _private(live.parent)
                    shutil.copyfile(saved, live)
                    os.chmod(live, 0o600)
                elif live.is_file():
                    live.unlink()
                continue
            if live.is_dir():
                shutil.rmtree(live)
            if saved.is_dir():
                _private(live.parent)
                shutil.copytree(saved, live, symlinks=False)
        return before

    def view_text(self):
        rows = self.entries()
        if not rows:
            return 'Бэкапов самоулучшений пока нет. Перед каждым изменением памяти, скиллов или своих правил агент делает бэкап.'
        lines = ['Бэкапы перед самоулучшениями (новые внизу; ' + str(self.root) + '):']
        for row in rows[-12:]:
            lines.append('  ' + row['id'] + ' · ' + describe(row))
        lines += ['', '/self rollback — откатить последнее изменение · /self rollback <id> — вернуть состояние до него']
        return '\n'.join(lines)


def describe(row):
    when = time.strftime('%d.%m %H:%M', time.localtime(row.get('t', 0)))
    label = _LABELS.get(row.get('tool'), row.get('tool') or '?')
    reason = row.get('reason') or ''
    return when + ' · перед: ' + label + (' — ' + reason[:80] if reason else '')


class GuardedRegistrar:
    """Registers tools on an executor, wrapping the self-improving ones: a backup first, then the write.

    A proxy, not a patch: the executor object itself is never changed (attempts.runtime_intact pins it)."""

    def __init__(self, executor, backups, on_backup=None):
        self._executor = executor
        self._backups = backups
        self._on_backup = on_backup

    def __getattr__(self, name):
        return getattr(self._executor, name)

    def add_tool(self, schema, handler, *args, **kwargs):
        name = (schema.get('function') or {}).get('name') if isinstance(schema, dict) else None
        if name in WRITE_TOOLS and self._backups is not None:
            handler = self._wrap(name, handler)
        return self._executor.add_tool(schema, handler, *args, **kwargs)

    def _wrap(self, name, inner):
        backups, on_backup = self._backups, self._on_backup

        def handler(arguments):
            reason = ''
            if isinstance(arguments, dict):
                reason = arguments.get('reason') or arguments.get('content') or arguments.get('statement') \
                    or arguments.get('name') or ''
            try:
                backup_id = backups.snapshot(name, reason)
            except OSError:
                backup_id = None                # never block learning because a backup could not be written
            if backup_id and callable(on_backup):
                try:
                    on_backup(backup_id, name)
                except Exception:  # noqa: BLE001 - a notice never breaks a tool call
                    pass
            return inner(arguments)
        return handler
