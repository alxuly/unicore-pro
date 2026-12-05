""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import shutil
import socket
import sqlite3
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from . import session_mirror as sm

FOLDER = 'sync'
MAX_BUNDLE = 300 * 1024 * 1024
KINDS = ('cli', 'pro', 'phone')
COPIED = 'sync.copied'
MERGED = 'sync.merged'
LABEL = 'session.label.changed'


# ------------------------------------------------------------------ this device

def device_kind() -> str:
    kind = os.environ.get('UNICORE_DEVICE_KIND', '')
    if kind in KINDS:
        return kind
    return 'pro' if os.environ.get('UNICORE_FLAVOR') == 'pro' else 'cli'


def _folder(state_dir) -> Path:
    folder = Path(state_dir) / FOLDER
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def _read(path, default):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError):
        return default


def _write(path, value):
    path = Path(path)
    temp = path.with_name(path.name + '.%d.tmp' % os.getpid())
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding='utf-8')
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    os.replace(temp, path)


def device(state_dir) -> dict:
    """{'id', 'name', 'kind'} of this [unicore] store (made once)."""
    path = _folder(state_dir) / 'device.json'
    data = _read(path, {})
    if not data.get('id'):
        data = {'id': uuid.uuid4().hex, 'name': (os.environ.get('UNICORE_REMOTE_NAME') or socket.gethostname())[:60] or 'Компьютер'}
        _write(path, data)
    return dict(data, kind=device_kind())


# ------------------------------------------------------------------ what this store has

def _hash(body) -> str:
    return hashlib.sha256((body if isinstance(body, str) else str(body)).encode('utf-8', 'replace')).hexdigest()[:16]


def _events(db, schema, sid, kind):
    for (payload,) in db.execute(f'SELECT payload FROM {schema}.v2_events WHERE session_id=? AND kind=? ORDER BY seq',
                                 (sid, kind)):
        try:
            value = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            yield value


def manifest(state_dir) -> dict:
    """Every conversation of this store: id, project, updated, title, message hashes, tree digest, and whether it
    is a copy of another device's conversation (never sent back to that device)."""
    path = Path(state_dir) / 'sessions.sqlite3'
    items = []
    if path.is_file():
        db = sqlite3.connect(sm._ro(path), uri=True, timeout=10)
        try:
            roots = db.execute('SELECT id, root, updated_at FROM v2_sessions WHERE parent_id IS NULL ORDER BY updated_at').fetchall()
            ids = [row[0] for row in roots]
            try:
                from .sessions_picker import titles
                names = titles(state_dir, ids)
            except Exception:  # noqa: BLE001 - a title is decoration
                names = {}
            for sid, root, updated in roots:
                hashes = [_hash(body) for (body,) in db.execute(
                    'SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq', (sid,))]
                if not hashes:
                    continue                               # an empty window: nothing to carry
                copy = next(iter(_events(db, 'main', sid, COPIED)), None)
                title, count = names.get(sid) or ('', 0)
                items.append({'id': sid, 'project': root, 'updated': str(updated), 'title': title[:200], 'count': count,
                              'hashes': hashes, 'digest': sm.digest(db, 'main', sm._tree(db, 'main', sid)),
                              'copy_of': copy and {'device': copy.get('device'), 'id': copy.get('source_id')}})
        finally:
            db.close()
    return {'device': device(state_dir), 'sessions': items, 'version': 1}


# ------------------------------------------------------------------ what to do

def plan(mine: dict, theirs: dict, *, resolved: dict | None = None, busy=()) -> dict:
    """Compare two manifests. Returns lists of {'id', 'title', …} under push / pull / replace_there /
    replace_here / conflict / same / busy (busy: the open session; it waits)."""
    me, other = mine['device'], theirs['device']
    resolved = resolved or {}
    here = {item['id']: item for item in mine['sessions']}
    there = {item['id']: item for item in theirs['sessions']}
    out = {key: [] for key in ('push', 'pull', 'replace_there', 'replace_here', 'conflict', 'same', 'busy')}

    def brief(item, **extra):
        return dict({'id': item['id'], 'title': item.get('title') or ('Сессия ' + item['id'][:8]),
                     'project': item.get('project', ''), 'count': item.get('count', 0), 'updated': item.get('updated', '')}, **extra)

    for sid in sorted(set(here) | set(there), key=lambda key: (here.get(key) or there.get(key)).get('updated', '')):
        a, b = here.get(sid), there.get(sid)
        if a and not b:
            if (a.get('copy_of') or {}).get('device') != other.get('id'):
                out['push'].append(brief(a))
            continue
        if b and not a:
            if (b.get('copy_of') or {}).get('device') != me.get('id'):
                out['pull'].append(brief(b))
            continue
        if a['digest'] == b['digest']:
            out['same'].append(brief(a))
            continue
        if resolved.get(sid) == [a['digest'], b['digest']]:
            out['same'].append(brief(a, kept='copies'))     # both versions kept last time and neither moved since
            continue
        ha, hb = a['hashes'], b['hashes']
        grows_there = len(ha) > len(hb) and ha[:len(hb)] == hb
        if sid in busy and not grows_there and not (ha == hb and a.get('updated', '') >= b.get('updated', '')):
            out['busy'].append(brief(a))                  # it would change here, under the open window
        elif len(hb) > len(ha) and hb[:len(ha)] == ha:
            out['replace_here'].append(brief(b))
        elif grows_there:
            out['replace_there'].append(brief(a))
        elif ha == hb:                                      # the same talk, executors differ: the newer wins
            (out['replace_here'] if b.get('updated', '') > a.get('updated', '') else out['replace_there']).append(brief(a))
        else:
            common = 0
            for x, y in zip(ha, hb):
                if x != y:
                    break
                common += 1
            out['conflict'].append(brief(a, common=common, here=len(ha) - common, there=len(hb) - common,
                                         there_title=b.get('title', ''), there_updated=b.get('updated', '')))
    out['device'] = other
    return out


# ------------------------------------------------------------------ bundles (a zip: sessions.sqlite3 + extras/)

def _new_store(path):
    from .sessions import SessionStore
    with SessionStore(path):
        pass


def _insert_tree(db, src, dst, tree, ids, *, root_path=None):
    """Copy the session rows, messages, events, attempts and actions of `tree` from schema `src` to `dst` under
    `ids` (old id → new id)."""
    session_cols = sm._columns(db, src, 'v2_sessions')
    attempt_cols = sm._columns(db, src, 'v2_attempts')
    action_cols = [c for c in sm._columns(db, src, 'v2_actions') if c != 'seq']
    for ident in tree:
        row = dict(zip(session_cols, db.execute(f'SELECT {",".join(session_cols)} FROM {src}.v2_sessions WHERE id=?',
                                                (ident,)).fetchone()))
        row['id'] = ids[ident]
        if row.get('parent_id') is not None:
            row['parent_id'] = ids.get(row['parent_id'], row['parent_id'])
        if root_path is not None:
            row['root'] = root_path
        db.execute(f'INSERT INTO {dst}.v2_sessions ({",".join(row)}) VALUES ({",".join("?" * len(row))})', tuple(row.values()))
    for ident in tree:
        new, seqs = ids[ident], {}
        for seq, body in db.execute(f'SELECT seq, body FROM {src}.v2_messages WHERE session_id=? ORDER BY seq', (ident,)).fetchall():
            seqs[seq] = db.execute(f'INSERT INTO {dst}.v2_messages (session_id, body) VALUES (?, ?)', (new, body)).lastrowid
        db.execute(f'INSERT INTO {dst}.v2_events (session_id, kind, payload, created_at) '
                   f'SELECT ?, kind, payload, created_at FROM {src}.v2_events WHERE session_id=? ORDER BY seq', (new, ident))
        for values in db.execute(f'SELECT {",".join(attempt_cols)} FROM {src}.v2_attempts WHERE session_id=?', (ident,)).fetchall():
            row = dict(zip(attempt_cols, values), session_id=new)
            db.execute(f'INSERT INTO {dst}.v2_attempts ({",".join(row)}) VALUES ({",".join("?" * len(row))})', tuple(row.values()))
        for values in db.execute(f'SELECT {",".join(action_cols)} FROM {src}.v2_actions WHERE session_id=? ORDER BY seq',
                                 (ident,)).fetchall():
            row = dict(zip(action_cols, values), session_id=new)
            if row.get('message_seq') is not None:
                row['message_seq'] = seqs.get(row['message_seq'])
            if new != ident or db.execute(f'SELECT 1 FROM {dst}.v2_actions WHERE action_id=?', (row['action_id'],)).fetchone():
                row['action_id'] = uuid.uuid4().hex
            db.execute(f'INSERT INTO {dst}.v2_actions ({",".join(row)}) VALUES ({",".join("?" * len(row))})', tuple(row.values()))


EXTRAS = ('memory', 'skills', 'self/RULES.md')


def bundle(state_dir, ids, *, extras=True) -> bytes:
    """A zip of these conversations (with their executors) and, with extras, memory and skills."""
    state_dir = Path(state_dir)
    work = Path(tempfile.mkdtemp(prefix='unicore-sync-'))
    try:
        part = work / 'sessions.sqlite3'
        _new_store(part)
        source = state_dir / 'sessions.sqlite3'
        if ids and source.is_file():
            db = sqlite3.connect(part, timeout=30, isolation_level=None)
            try:
                db.execute('ATTACH DATABASE ? AS src', (str(source),))
                db.execute('BEGIN')
                for sid in dict.fromkeys(ids):
                    if not db.execute('SELECT 1 FROM src.v2_sessions WHERE id=? AND parent_id IS NULL', (sid,)).fetchone():
                        continue
                    tree = sm._tree(db, 'src', sid)
                    _insert_tree(db, 'src', 'main', tree, {ident: ident for ident in tree})
                db.execute('COMMIT')
            finally:
                db.close()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.write(part, 'sessions.sqlite3')
            archive.writestr('device.json', json.dumps(device(state_dir), ensure_ascii=False))
            if extras:
                for name in EXTRAS:
                    path = state_dir / name
                    files = [path] if path.is_file() else sorted(p for p in path.rglob('*') if p.is_file()) if path.is_dir() else []
                    for file in files:
                        if file.is_symlink() or file.stat().st_size > 5 * 1024 * 1024:
                            continue
                        archive.write(file, 'extras/' + file.relative_to(state_dir).as_posix())
        return buffer.getvalue()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _open_bundle(data: bytes, work: Path) -> tuple[Path, Path | None, dict]:
    if len(data) > MAX_BUNDLE:
        raise ValueError('Пакет синхронизации слишком большой')
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            name = info.filename
            parts = Path(name).parts
            if name.startswith(('/', '\\')) or '..' in parts or ':' in name or info.is_dir():
                continue
            if name not in ('sessions.sqlite3', 'device.json') and not name.startswith('extras/'):
                continue
            total += info.file_size
            if total > MAX_BUNDLE * 4:
                raise ValueError('Пакет синхронизации слишком большой')
            target = work / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, open(target, 'wb') as dst:
                shutil.copyfileobj(src, dst)
    sessions = work / 'sessions.sqlite3'
    if not sessions.is_file():
        raise ValueError('В пакете нет сессий')
    extras = work / 'extras'
    return sessions, (extras if extras.is_dir() else None), _read(work / 'device.json', {})


def _label(db, sid, text):
    root = db.execute('SELECT root FROM main.v2_sessions WHERE id=?', (sid,)).fetchone()[0]
    text = ' '.join(str(text).split())[:80].strip() or 'Сессия'
    payload = json.dumps({'schema_version': 1, 'session_id': sid, 'project': root, 'revision': 1, 'label': text},
                         ensure_ascii=False)
    if len(payload.encode('utf-8')) <= 8192:
        db.execute('INSERT INTO main.v2_events (session_id, kind, payload, created_at) VALUES (?,?,?,?)',
                   (sid, LABEL, payload, time.strftime('%Y-%m-%dT%H:%M:%S')))


def _delete_tree(db, tree):
    marks = ','.join('?' * len(tree))
    for table in sm.TABLES:
        db.execute(f'DELETE FROM main.{table} WHERE session_id IN ({marks})', tree)
    db.execute(f'DELETE FROM main.v2_sessions WHERE id IN ({marks})', tree)


def _project_map(state_dir, projects=()):
    """Another device's project folder → this device's folder of the same name (the person's projects are the same
    folders under other paths: /Users/me/work/site on the Mac, C:\\work\\site on Windows); unknown ones stay as
    they are."""
    known = {}
    try:
        from . import folders
        listed = [item.get('path') for item in folders.read(state_dir)]
    except Exception:  # noqa: BLE001
        listed = []
    for path in list(projects) + listed:
        if path and os.path.isdir(path):
            known.setdefault(_base(path), str(path))

    def mapped(path):
        if not isinstance(path, str) or os.path.isdir(path):
            return path
        return known.get(_base(path), path)
    return mapped


def _base(path) -> str:
    return str(path).replace('\\', '/').rstrip('/').rsplit('/', 1)[-1].casefold()


def apply(state_dir, data: bytes, ops: list, *, busy=(), projects=()) -> dict:
    """Apply a bundle to this store. ops: [{'id', 'op': 'add'|'replace'|'copy'|'merge', 'title'?}], where
    copy keeps the incoming version beside this one (named «… · <kind>»), merge appends the incoming continuation
    to this one. Memory and skills of the bundle are merged in too. Returns a report."""
    state_dir = Path(state_dir)
    report = {'added': 0, 'replaced': 0, 'copied': 0, 'merged': 0, 'skipped': 0, 'memory': 0, 'skills': 0, 'backup': None, 'ids': {}}
    work = Path(tempfile.mkdtemp(prefix='unicore-sync-'))
    try:
        source, extras, origin = _open_bundle(data, work)
        tag = origin.get('kind') if origin.get('kind') in KINDS else 'cli'
        map_root = _project_map(state_dir, projects)
        target = state_dir / 'sessions.sqlite3'
        if not target.is_file():
            _new_store(target)
        if ops:
            backup = sm.backup(target, size_limit=sm.FULL_BACKUP_LIMIT)
            report['backup'] = str(backup) if backup else None
        db = sqlite3.connect(target, timeout=30, isolation_level=None)
        try:
            db.execute('ATTACH DATABASE ? AS src', (str(source),))
            db.execute('BEGIN IMMEDIATE')
            journal = []
            for op in ops:
                sid, kind = str(op.get('id') or ''), op.get('op')
                if not db.execute('SELECT 1 FROM src.v2_sessions WHERE id=? AND parent_id IS NULL', (sid,)).fetchone() \
                        or kind not in ('add', 'replace', 'copy', 'merge'):
                    report['skipped'] += 1
                    continue
                tree = sm._tree(db, 'src', sid)
                mine = db.execute('SELECT 1 FROM main.v2_sessions WHERE id=?', (sid,)).fetchone()
                if sid in busy and mine and kind in ('replace', 'merge'):
                    report['skipped'] += 1
                    continue
                if kind == 'add' and mine:
                    kind = 'copy'
                if kind == 'replace' and mine:
                    _delete_tree(db, sm._tree(db, 'main', sid))
                if kind == 'merge' and mine:
                    ours = [b for (b,) in db.execute('SELECT body FROM main.v2_messages WHERE session_id=? ORDER BY seq', (sid,))]
                    theirs = [b for (b,) in db.execute('SELECT body FROM src.v2_messages WHERE session_id=? ORDER BY seq', (sid,))]
                    common = 0
                    for x, y in zip(ours, theirs):
                        if x != y:
                            break
                        common += 1
                    for body in theirs[common:]:
                        db.execute('INSERT INTO main.v2_messages (session_id, body) VALUES (?, ?)', (sid, body))
                    db.execute('INSERT INTO main.v2_events (session_id, kind, payload, created_at) VALUES (?,?,?,?)',
                               (sid, MERGED, json.dumps({'device': origin.get('id'), 'kind': tag, 'common': common,
                                                         'added': len(theirs) - common}), time.strftime('%Y-%m-%dT%H:%M:%S')))
                    db.execute("UPDATE main.v2_sessions SET updated_at=? WHERE id=?", (time.strftime('%Y-%m-%dT%H:%M:%S'), sid))
                    report['merged'] += 1
                    journal.append({'kind': 'merge', 'source_id': sid, 'local_ids': [sid]})
                    continue
                if kind == 'copy':
                    ids = {ident: uuid.uuid4().hex for ident in tree}
                else:
                    ids = {ident: (uuid.uuid4().hex if ident != sid and db.execute(
                        'SELECT 1 FROM main.v2_sessions WHERE id=?', (ident,)).fetchone() else ident) for ident in tree}
                _insert_tree(db, 'src', 'main', tree, ids)
                for ident in tree:
                    root = db.execute('SELECT root FROM main.v2_sessions WHERE id=?', (ids[ident],)).fetchone()[0]
                    if map_root(root) != root:
                        db.execute('UPDATE main.v2_sessions SET root=? WHERE id=?', (map_root(root), ids[ident]))
                if kind == 'copy':
                    db.execute('INSERT INTO main.v2_events (session_id, kind, payload, created_at) VALUES (?,?,?,?)',
                               (ids[sid], COPIED, json.dumps({'device': origin.get('id'), 'kind': tag, 'source_id': sid,
                                                              'name': origin.get('name', '')}, ensure_ascii=False),
                                time.strftime('%Y-%m-%dT%H:%M:%S')))
                    _label(db, ids[sid], '%s · %s' % ((op.get('title') or 'Сессия')[:68], tag))
                report['ids'][sid] = ids[sid]
                report[{'add': 'added', 'replace': 'replaced', 'copy': 'copied'}[kind if mine or kind == 'copy' else 'add']] += 1
                journal.append({'kind': kind, 'source_id': sid, 'local_ids': [ids[ident] for ident in tree]})
            db.execute('COMMIT')
            if journal:
                sm._journal(target, 'sync ' + tag + ' ' + str(origin.get('name', '')), journal)
        except BaseException:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise
        finally:
            db.close()
        if extras is not None:
            try:
                got = sm.merge_extras(extras, state_dir)
                report['memory'], report['skills'] = got.get('memory', 0) + got.get('rules', 0), got.get('skills', 0)
            except Exception as exc:  # noqa: BLE001 - the sessions are in; memory is retried next time
                report['memory_error'] = str(exc)[:200]
        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------ the other device

def peers(state_dir) -> list:
    return _read(_folder(state_dir) / 'peers.json', [])


def _save_peers(state_dir, items):
    _write(_folder(state_dir) / 'peers.json', items[-20:])


def public_peers(state_dir) -> list:
    """The paired devices without their keys (for the window)."""
    return [{k: v for k, v in item.items() if k != 'token'} for item in peers(state_dir)]


def _address(text) -> str:
    text = str(text or '').strip().rstrip('/')
    if not text:
        raise ValueError('Укажите адрес другого устройства (Tailscale): имя или 100.x.y.z')
    if '://' not in text:
        text = 'http://' + text
    host = text.split('://', 1)[1].split('/')[0]
    if host.startswith('['):
        has_port = ']:' in host
    else:
        has_port = host.count(':') == 1
    return text if has_port else text + ':8765'


def _request(url, *, token='', data=None, raw=False, timeout=60, kind='application/json'):
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))     # the tailnet, never a proxy
    headers = {'X-Unicore-Token': token} if token else {}
    body = None
    if data is not None:
        body = data if isinstance(data, bytes) else json.dumps(data).encode('utf-8')
        headers['Content-Type'] = 'application/octet-stream' if isinstance(data, bytes) else kind
    request = urllib.request.Request(url, data=body, headers=headers, method='POST' if body is not None else 'GET')
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = response.read(MAX_BUNDLE + 1)
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read(4096).decode('utf-8')).get('error') or ''
        except (ValueError, OSError, AttributeError):
            message = ''
        if exc.code == 401:
            message = 'Устройство не узнало ключ: соединитесь заново кодом'
        raise ValueError(message or 'Другое устройство ответило %d' % exc.code) from None
    except (OSError, ValueError) as exc:
        raise ValueError('Не удалось связаться с %s: %s. Включён ли там «Удалённый доступ» и Tailscale?' % (
            url.split('/api/')[0], getattr(exc, 'reason', exc))) from None
    if len(payload) > MAX_BUNDLE:
        raise ValueError('Ответ слишком большой')
    return payload if raw else json.loads(payload.decode('utf-8') or '{}')


def pair(state_dir, address, code, name='') -> dict:
    """Pair with another device by its 6-digit code; its key is kept here."""
    base = _address(address)
    me = device(state_dir)
    answer = _request(base + '/api/pair', data={'code': str(code or ''), 'name': (name or me['name']) + ' (синхронизация)'})
    token = answer.get('token')
    if not token:
        raise ValueError('Другое устройство не выдало ключ')
    theirs = _request(base + '/api/sync/manifest?brief=1', token=token).get('device') or {}
    items = [item for item in peers(state_dir) if item.get('address') != base and item.get('id') != theirs.get('id')]
    item = {'id': theirs.get('id') or secrets.token_hex(8), 'name': theirs.get('name') or base, 'kind': theirs.get('kind', 'cli'),
            'address': base, 'token': token, 'paired': int(time.time()), 'synced': 0}
    items.append(item)
    _save_peers(state_dir, items)
    return {k: v for k, v in item.items() if k != 'token'}


def forget(state_dir, peer_id) -> bool:
    items = peers(state_dir)
    left = [item for item in items if item.get('id') != peer_id]
    _save_peers(state_dir, left)
    return len(left) != len(items)


def _peer(state_dir, peer_id):
    for item in peers(state_dir):
        if item.get('id') == peer_id or (not peer_id and len(peers(state_dir)) == 1):
            return item
    raise ValueError('Нет такого устройства: соединитесь с ним в «Устройствах»')


def _resolved(state_dir, peer_id) -> dict:
    return _read(_folder(state_dir) / 'resolved.json', {}).get(peer_id, {})


def _remember_resolved(state_dir, peer_id, values: dict):
    path = _folder(state_dir) / 'resolved.json'
    data = _read(path, {})
    data.setdefault(peer_id, {}).update(values)
    _write(path, data)


def remote_plan(state_dir, peer_id, *, busy=()) -> dict:
    peer = _peer(state_dir, peer_id)
    theirs = _request(peer['address'] + '/api/sync/manifest', token=peer['token'])
    result = plan(manifest(state_dir), theirs, resolved=_resolved(state_dir, peer['id']), busy=busy)
    result['peer'] = {k: v for k, v in peer.items() if k != 'token'}
    return result


def run(state_dir, peer_id, *, choices: dict | None = None, default='copy', busy=(), memory=True, projects=()) -> dict:
    """Sync with a paired device. choices: {session id: 'copy'|'merge'|'skip'} for the conflicts (default for the
    rest). Returns {'here': report, 'there': report, 'plan': counts}."""
    peer = _peer(state_dir, peer_id)
    mine_before = manifest(state_dir)
    theirs = _request(peer['address'] + '/api/sync/manifest', token=peer['token'])
    steps = plan(mine_before, theirs, resolved=_resolved(state_dir, peer['id']), busy=busy)
    choices = choices or {}
    here_ops, there_ops, pull_ids, push_ids = [], [], [], []
    for item in steps['pull']:
        here_ops.append({'id': item['id'], 'op': 'add'}); pull_ids.append(item['id'])
    for item in steps['replace_here']:
        here_ops.append({'id': item['id'], 'op': 'replace'}); pull_ids.append(item['id'])
    for item in steps['push']:
        there_ops.append({'id': item['id'], 'op': 'add'}); push_ids.append(item['id'])
    for item in steps['replace_there']:
        there_ops.append({'id': item['id'], 'op': 'replace'}); push_ids.append(item['id'])
    copies = []
    merges = []
    for item in steps['conflict']:
        choice = choices.get(item['id'], default)
        if choice == 'copy':
            here_ops.append({'id': item['id'], 'op': 'copy', 'title': item.get('there_title') or item['title']})
            there_ops.append({'id': item['id'], 'op': 'copy', 'title': item['title']})
            pull_ids.append(item['id']); push_ids.append(item['id']); copies.append(item['id'])
        elif choice == 'merge':
            here_ops.append({'id': item['id'], 'op': 'merge'}); pull_ids.append(item['id']); merges.append(item['id'])
    report = {'peer': {k: v for k, v in peer.items() if k != 'token'},
              'plan': {key: len(steps[key]) for key in ('push', 'pull', 'replace_there', 'replace_here', 'conflict', 'same', 'busy')}}
    if pull_ids or memory:
        data = _request(peer['address'] + '/api/sync/bundle', token=peer['token'], raw=True, timeout=600,
                        data={'ids': pull_ids, 'extras': bool(memory)})
        report['here'] = apply(state_dir, data, here_ops, busy=busy, projects=projects)
    if merges:
        # the merged conversation replaces the other side's version, so both devices end up with the same one
        there_ops += [{'id': sid, 'op': 'replace'} for sid in merges]
        push_ids += merges
    if push_ids or memory:
        payload = bundle(state_dir, push_ids, extras=memory)
        report['there'] = _request(peer['address'] + '/api/sync/import', token=peer['token'], timeout=600,
                                   data=_framed(there_ops, payload))
    if copies:
        after_here = {item['id']: item['digest'] for item in manifest(state_dir)['sessions']}
        after_there = {item['id']: item['digest'] for item in
                       _request(peer['address'] + '/api/sync/manifest', token=peer['token'])['sessions']}
        values = {sid: [after_here.get(sid), after_there.get(sid)] for sid in copies}
        _remember_resolved(state_dir, peer['id'], values)
        try:
            _request(peer['address'] + '/api/sync/resolved', token=peer['token'],
                     data={'device': device(state_dir)['id'], 'values': {sid: [b, a] for sid, (a, b) in values.items()}})
        except ValueError:
            pass
    items = peers(state_dir)
    for item in items:
        if item.get('id') == peer['id']:
            item['synced'] = int(time.time())
    _save_peers(state_dir, items)
    return report


# the push carries its operations in front of the zip: 4 bytes of length, the JSON, then the zip

def _framed(ops, payload: bytes) -> bytes:
    head = json.dumps({'ops': ops}).encode('utf-8')
    return len(head).to_bytes(4, 'big') + head + payload


def unframe(data: bytes) -> tuple[list, bytes]:
    if len(data) < 4:
        raise ValueError('Пустой пакет')
    size = int.from_bytes(data[:4], 'big')
    if size > 10 * 1024 * 1024 or len(data) < 4 + size:
        raise ValueError('Повреждённый пакет')
    head = json.loads(data[4:4 + size].decode('utf-8'))
    ops = head.get('ops') if isinstance(head, dict) else None
    return (ops if isinstance(ops, list) else []), data[4 + size:]


def accept_resolved(state_dir, data: dict):
    values = data.get('values') if isinstance(data.get('values'), dict) else {}
    clean = {str(k): v for k, v in values.items() if isinstance(v, list) and len(v) == 2}
    if data.get('device') and clean:
        _remember_resolved(state_dir, str(data['device']), clean)
    return {'ok': True}
