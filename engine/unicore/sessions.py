"""Private SQLite conversation storage and crash-safe, exclusive run leases."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from .db_lock import locked
import time
from urllib.parse import urlsplit
import uuid

from . import platform_compat


class SessionStoreError(RuntimeError):
    pass


class SessionBusyError(SessionStoreError):
    pass


_PROFILE_FIELDS = {'model', 'base_url', 'api_key_env', 'context_window', 'max_output', 'slots', 'timeout', 'stream_usage'}
_STATUSES = {'pending', 'running', 'completed', 'failed', 'cancelled', 'limited'}
_ID = re.compile(r'^[0-9a-f]{32}$')


def _opened_identity(path):
    info=Path(path).lstat()
    if not stat.S_ISREG(info.st_mode):raise SessionStoreError('Session database identity is unavailable')
    return info.st_dev,info.st_ino


def validate_private_file(path, descriptor=None):
    """Reject linked/special/foreign state entries before any chmod or SQLite write."""
    try:
        info = os.fstat(descriptor) if descriptor is not None else Path(path).lstat()
    except FileNotFoundError:
        if descriptor is None:
            return
        raise
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not platform_compat.owned_by_me(info) or not platform_compat.mode_private(info, 0o022)):
        raise SessionStoreError('Private state file must be a singly-linked owned regular file without shared write permissions')


def validate_private_directory(path):
    info = Path(path).lstat()
    if (not stat.S_ISDIR(info.st_mode) or not platform_compat.owned_by_me(info)
            or not platform_compat.mode_private(info, 0o022)):
        raise SessionStoreError('Private state directory must be owned and not writable by other users')


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    except (ValueError, TypeError) as exc:
        raise SessionStoreError('Session data must be JSON-compatible') from exc


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise SessionStoreError('Invalid session ID')
    return value


def _profile(value):
    if not isinstance(value, dict) or set(value) - _PROFILE_FIELDS:
        raise SessionStoreError('Profile must contain only ModelProfile configuration fields')
    if 'stream_usage' in value and type(value['stream_usage']) is not bool:
        raise SessionStoreError('stream_usage must be a boolean')
    if any(isinstance(item, (dict, list)) for item in value.values()):
        raise SessionStoreError('Profile fields must be scalar configuration values')
    if 'base_url' in value:
        try:
            url = urlsplit(value['base_url'])
            if url.username or url.password or url.query or url.fragment:
                raise ValueError()
        except (TypeError, ValueError) as exc:
            raise SessionStoreError('Profile endpoint must not contain credentials or query parameters') from exc
    if 'api_key_env' in value:
        name = value['api_key_env']
        if not isinstance(name, str) or (name and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name)):
            raise SessionStoreError('Profile credential reference must be an environment variable name')
    _json(value)
    return value


def _root(value):
    try:
        path = Path(value)
        if not path.is_absolute() or not path.is_dir() or path.resolve() != path:
            raise ValueError()
    except (TypeError, ValueError, OSError) as exc:
        raise SessionStoreError('Session project root must be an existing canonical absolute directory') from exc
    return str(path)


def _now():
    return datetime.now(timezone.utc).isoformat()


class SessionStore:
    """A synchronized connection may be safely shared by Ultra child threads.

    Every record operation is one transaction. A per-session OS lock, rather
    than a PID or expiry timestamp, fences live runs and is released on crash.
    """

    def __init__(self, path, *, private_files=False):
        self.private_files = private_files
        self.path = Path(path).expanduser().absolute()
        self._lock = threading.RLock()
        self._closed = False
        self._lease_handles = {}
        self._attempt_owners = {}
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.private_files:
            validate_private_directory(self.path.parent)
            for suffix in ('', '-journal', '-wal', '-shm'):
                validate_private_file(Path(str(self.path) + suffix))
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
        try:
            descriptor = os.open(str(self.path), flags, 0o600)
            try:
                info=os.fstat(descriptor)
                opened=(info.st_dev,info.st_ino)
                if not stat.S_ISREG(info.st_mode):raise SessionStoreError('Session database must be regular')
                if self.private_files:
                    validate_private_file(self.path, descriptor)
                    platform_compat.fchmod(descriptor, 0o600, self.path)
                else:
                    os.chmod(self.path, 0o600)
            finally:
                os.close(descriptor)
            if _opened_identity(self.path)!=opened:raise SessionStoreError('Session database changed before open')
            self._db = locked(sqlite3.connect(str(self.path), timeout=10, check_same_thread=False), self)
            if _opened_identity(self.path)!=opened:raise SessionStoreError('Session database changed during open')
            self._db.row_factory = sqlite3.Row
            self._db.execute('PRAGMA foreign_keys=ON')
            self._db.execute('PRAGMA synchronous=FULL')
            version = self._db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1, 2):
                raise SessionStoreError('Unsupported session database version')
            if version in (0, 1):
                if self._db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('v2_format','v2_sessions','v2_actions') LIMIT 1").fetchone():
                    raise SessionStoreError('Session format/version mismatch; downgrade refused')
                self._db.execute('BEGIN EXCLUSIVE')
                try:
                    if self._db.execute('PRAGMA user_version').fetchone()[0] != version:
                        raise SessionStoreError('Session migration changed; reopen database')
                    for statement in (
                        'CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, root TEXT NOT NULL, profile TEXT NOT NULL, agent TEXT NOT NULL, parent_id TEXT REFERENCES sessions(id), status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)',
                        'CREATE TABLE IF NOT EXISTS messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id), body TEXT NOT NULL)',
                        'CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id), kind TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)',
                    ):
                        self._db.execute(statement)
                    for name in ('sessions', 'messages', 'events'):
                        self._db.execute('ALTER TABLE ' + name + ' RENAME TO v2_' + name)
                        self._db.execute('CREATE VIEW ' + name + ' AS SELECT * FROM v2_' + name)
                    from .attempts import SCHEMA
                    for statement in SCHEMA:
                        self._db.execute(statement)
                    self._db.execute('CREATE INDEX IF NOT EXISTS v2_messages_session ON v2_messages(session_id,seq)')
                    self._db.execute('CREATE INDEX IF NOT EXISTS v2_events_session ON v2_events(session_id,seq)')
                    self._db.execute('PRAGMA user_version=2')
                    self._db.commit()
                except BaseException:
                    self._db.rollback()
                    raise
            from .attempts import validate_schema
            validate_schema(self._db)
            if _opened_identity(self.path)!=opened:raise SessionStoreError('Session database changed during setup')
            self._opened_identity=opened
        except (OSError, sqlite3.Error) as exc:
            if hasattr(self, '_db'):
                self._db.close()
            raise SessionStoreError('Cannot open session database: {}'.format(exc)) from exc
        except BaseException:
            if hasattr(self, '_db'):
                self._db.close()
            raise

    @classmethod
    def open_existing(cls, path, *, selection_proof):
        """Picker setup only: existing fenced DB, no create/chmod/migration."""
        from .session_catalog import SetupProof
        if type(selection_proof) is not SetupProof:
            raise SessionStoreError('Existing store requires a live selection guard')
        path = Path(path).expanduser().absolute()
        selection_proof._validate_open_path(path)
        self = cls.__new__(cls)
        self.private_files = False
        self.path = path
        self._lock = threading.RLock()
        self._closed = False
        self._lease_handles = {}
        self._attempt_owners = {}
        try:
            opened=_opened_identity(path)
            self._db = locked(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True, timeout=.25, check_same_thread=False), self)
            if _opened_identity(path)!=opened:raise SessionStoreError('Session database changed during open')
            self._db.row_factory = sqlite3.Row
            self._db.execute('PRAGMA foreign_keys=ON')
            self._db.execute('PRAGMA synchronous=FULL')
            from .attempts import validate_schema
            validate_schema(self._db)
            selection_proof.validate(self)
            if _opened_identity(path)!=opened:raise SessionStoreError('Session database changed during setup')
            self._opened_identity=opened
            return self
        except BaseException:
            if hasattr(self, '_db'):
                self._db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True

    def _exists(self, session_id):
        _identifier(session_id)
        if self._db.execute('SELECT 1 FROM v2_sessions WHERE id=?', (session_id,)).fetchone() is None:
            raise SessionStoreError('Session not found: {}'.format(session_id))

    def create(self, root, profile, *, agent='Alpha', parent_id=None):
        root = _root(Path(root).resolve())
        profile = _json(_profile(profile))
        if not isinstance(agent, str) or not agent.strip():
            raise SessionStoreError('Agent name is required')
        session_id = uuid.uuid4().hex
        now = _now()
        with self._lock, self._db:
            if parent_id is not None:
                self._exists(parent_id)
            self._db.execute('INSERT INTO v2_sessions VALUES (?,?,?,?,?,?,?,?)',
                             (session_id, root, profile, agent, parent_id, 'pending', now, now))
        return session_id

    def retarget(self, session_id, profile, changed):
        """The same model moved (another pod, another GPU, another context size): the session continues on the new
        profile. The change is journaled; no message is touched."""
        profile = _profile(profile)
        with self._lock, self._db:
            self._exists(session_id)
            old = json.loads(self._db.execute('SELECT profile FROM v2_sessions WHERE id=?', (session_id,)).fetchone()[0])
            self._db.execute('UPDATE v2_sessions SET profile=?, updated_at=? WHERE id=?', (_json(profile), _now(), session_id))
            self._insert_record(session_id, kind='profile.moved', payload={
                'fields': sorted(changed), 'from': {k: old.get(k) for k in sorted(changed)},
                'to': {k: profile.get(k) for k in sorted(changed)}})

    def load(self, session_id):
        with self._lock:
            self._exists(session_id)
            row = dict(self._db.execute('SELECT * FROM v2_sessions WHERE id=?', (session_id,)).fetchone())
            row['root'] = _root(row['root'])
            row['profile'] = _profile(json.loads(row['profile']))
            row['messages'] = [json.loads(item[0]) for item in self._db.execute(
                'SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq', (session_id,))]
            return row

    def list(self):
        """Return stored metadata, even when a historical root no longer exists.

        Conversation history and strict resumability checks belong to load().
        """
        with self._lock:
            rows = [dict(row) for row in self._db.execute(
                'SELECT * FROM v2_sessions ORDER BY created_at DESC, id')]
            for row in rows:
                row['profile'] = json.loads(row['profile'])
            return rows

    def record(self, session_id, *, message=None, kind=None, payload=None, status=None, owner=None):
        """Atomically persist a message, its event and/or a status transition."""
        with self._lock, self._db:
            if owner is not None:
                from .attempts import assert_owner
                assert_owner(self, owner)
                if owner.session_id != session_id:
                    raise SessionStoreError('Attempt session mismatch')
            self._insert_record(session_id, message=message, kind=kind, payload=payload, status=status)

    def _insert_record(self, session_id, *, message=None, kind=None, payload=None, status=None):
        """Caller holds lock and transaction; permits journal/message atomic commit."""
        if message is not None and not isinstance(message, dict):
            raise SessionStoreError('Message must be an object')
        if kind is not None and (not isinstance(kind, str) or not kind):
            raise SessionStoreError('Event kind is required')
        if kind is not None and payload is not None and not isinstance(payload, dict):
            raise SessionStoreError('Event payload must be an object')
        if status is not None and status not in _STATUSES:
            raise SessionStoreError('Invalid session status')
        body = _json(message) if message is not None else None
        data = _json(payload or {}) if kind is not None else None
        now = _now()
        self._exists(session_id)
        if body is not None:
            self._db.execute('INSERT INTO v2_messages(session_id,body) VALUES (?,?)', (session_id, body))
        if kind is not None:
            self._db.execute('INSERT INTO v2_events(session_id,kind,payload,created_at) VALUES (?,?,?,?)',
                             (session_id, kind, data, now))
        if status is None:
            self._db.execute('UPDATE v2_sessions SET updated_at=? WHERE id=?', (now, session_id))
        else:
            self._db.execute('UPDATE v2_sessions SET status=?,updated_at=? WHERE id=?', (status, now, session_id))

    def append(self, session_id, message):
        self.record(session_id, message=message)

    def status(self, session_id, status):
        self.record(session_id, status=status)

    def event(self, session_id, kind, payload):
        self.record(session_id, kind=kind, payload=payload)

    def events(self, session_id):
        with self._lock:
            self._exists(session_id)
            rows = self._db.execute('SELECT * FROM v2_events WHERE session_id=? ORDER BY seq', (session_id,))
            return [dict(row, payload=json.loads(row['payload'])) for row in rows]

    def recent_office_patch_events(self, session_id):
        """Load just the bounded receipt fields needed by the status bar; omit goals and summaries."""
        with self._lock:
            rows = self._db.execute("""
                SELECT kind, substr(json_extract(payload, '$.session_id'), 1, 33) AS session_id,
                       substr(json_extract(payload, '$.token'), 1, 33) AS token,
                       substr(json_extract(payload, '$.status'), 1, 32) AS status,
                       substr(json_extract(payload, '$.patch'), 1, 4097) AS patch,
                       substr(json_extract(payload, '$.sha256'), 1, 65) AS sha256
                  FROM v2_events WHERE session_id = ? AND kind IN
                   ('ultra.child_created', 'ultra.child_result', 'ultra.child_inspected',
                    'ultra.integration_intent', 'ultra.integration_complete')
                 ORDER BY seq DESC LIMIT 2049""", (_identifier(session_id),)).fetchall()
        return [dict(row) for row in reversed(rows[:2048])], len(rows) > 2048

    def recovery_metadata(self, parent_id, child_id=None):
        """Read bounded identity/status only under the existing connection lock.

        No messages, profiles, goals, summaries or artifact paths are returned.
        This method never opens/creates a database or changes durable state.
        """
        parent_id = _identifier(parent_id)
        if child_id is not None:
            child_id = _identifier(child_id)
        if not self._lock.acquire(timeout=1):
            raise SessionStoreError('recovery_metadata_busy')
        try:
            try:
                deadline = time.monotonic() + 1
                self._db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                parent = self._db.execute('SELECT CASE WHEN length(CAST(root AS BLOB))<=4096 THEN root ELSE NULL END AS root FROM v2_sessions WHERE id=?', (parent_id,)).fetchone()
                if parent is None:
                    raise SessionStoreError('recovery_parent_unavailable')
                if self._db.execute("SELECT 1 FROM v2_events WHERE session_id=? AND kind='ultra.child_created' AND length(CAST(payload AS BLOB))>1048576 LIMIT 1", (parent_id,)).fetchone():
                    raise SessionStoreError('recovery_metadata_oversized')
                rows = self._db.execute("""
                    SELECT CASE WHEN length(s.id)<=128 THEN s.id ELSE NULL END AS id,
                           CASE WHEN length(CAST(s.root AS BLOB))<=4096 THEN s.root ELSE NULL END AS root,
                           CASE WHEN length(s.parent_id)<=128 THEN s.parent_id ELSE NULL END AS parent_id,
                           CASE WHEN length(s.status)<=32 THEN s.status ELSE NULL END AS status,
                           CASE WHEN length(s.updated_at)<=128 THEN s.updated_at ELSE NULL END AS updated_at,
                           e.seq AS membership_seq,
                           (CASE WHEN length(CAST(e.payload AS BLOB))<=1048576 THEN CASE WHEN length(json_extract(e.payload,'$.token'))<=128 THEN json_extract(e.payload,'$.token') ELSE NULL END ELSE NULL END) AS token,
                           (CASE WHEN length(CAST(e.payload AS BLOB))<=1048576 THEN CASE WHEN length(json_extract(e.payload,'$.parent_head'))<=128 THEN json_extract(e.payload,'$.parent_head') ELSE NULL END ELSE NULL END) AS parent_head,
                           (SELECT coalesce(max(ce.seq),0) FROM v2_events ce WHERE ce.session_id=s.id) AS child_seq,
                           (SELECT count(*) FROM v2_events e2 WHERE e2.session_id=e.session_id
                            AND e2.kind='ultra.child_created'
                            AND (CASE WHEN length(CAST(e2.payload AS BLOB))<=1048576 THEN json_extract(e2.payload,'$.session_id') ELSE NULL END)=s.id) AS memberships
                    FROM v2_events e JOIN v2_sessions s ON s.id=(CASE WHEN length(CAST(e.payload AS BLOB))<=1048576 THEN json_extract(e.payload,'$.session_id') ELSE NULL END)
                    WHERE e.session_id=? AND e.kind='ultra.child_created'
                      AND (? IS NULL OR s.id=?)
                    ORDER BY e.seq DESC LIMIT 33
                """, (parent_id,child_id,child_id)).fetchall()
                return {'parent_root': parent['root'], 'children': [dict(row) for row in rows]}
            except sqlite3.Error:
                raise SessionStoreError('recovery_metadata_unavailable') from None
        finally:
            try:
                if not self._closed:
                    self._db.set_progress_handler(None, 0)
            finally:
                self._lock.release()

    @contextmanager
    def lease(self, session_id):
        with self._lock:
            self._exists(session_id)
        directory = self.path.parent / (self.path.name + '.leases')
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink():
            raise SessionStoreError('Session lease directory must not be a symlink')
        if self.private_files:
            validate_private_directory(directory)
            validate_private_file(directory / (session_id + '.lock'))
        os.chmod(directory, 0o700)
        descriptor = os.open(str(directory / (session_id + '.lock')),
                             os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        locked = False
        try:
            if self.private_files:
                validate_private_file(directory / (session_id + '.lock'), descriptor)
            if platform_compat.IS_WINDOWS:
                import msvcrt
                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b'0')
                os.lseek(descriptor, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise SessionBusyError('Session already has a live owner') from exc
            else:
                import fcntl
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise SessionBusyError('Session already has a live owner') from exc
            locked = True
            from .attempts import LeaseHandle
            handle = LeaseHandle(session_id, uuid.uuid4().hex, descriptor)
            with self._lock:
                self._lease_handles[handle.nonce] = handle
            yield handle
        finally:
            if locked:
                with self._lock:
                    self._lease_handles.pop(handle.nonce, None)
                    self._attempt_owners.pop(handle.nonce, None)
                if platform_compat.IS_WINDOWS:
                    import msvcrt
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def _office_resume_snapshot(connection, session_id):
    """Bounded read-only projection; caller owns connection/transaction/lease.

    No migration, repair, outcome inference, or event publication occurs here.
    Limits deliberately refuse very large histories instead of partial proof.
    """
    _identifier(session_id)
    from .attempts import validate_schema
    validate_schema(connection)
    def rows(table, columns, where, params, limit=4096, byte_limit=1048576):
        # Table/column names below are constants, never caller input.
        names=columns.split(',')
        oversized=' OR '.join('length(CAST('+name+' AS BLOB))>'+str(byte_limit) for name in names)
        if connection.execute('SELECT 1 FROM '+table+' WHERE ('+where+') AND ('+oversized+') LIMIT 1',params).fetchone():
            raise SessionStoreError('Office resume history exceeds safe bounds')
        size=connection.execute('SELECT coalesce(sum('+ '+'.join('coalesce(length(CAST('+name+' AS BLOB)),0)' for name in names)+'),0) FROM '+table+' WHERE '+where,params).fetchone()[0]
        if size>16*1024*1024:raise SessionStoreError('Office resume history exceeds safe bounds')
        result=connection.execute('SELECT '+columns+' FROM '+table+' WHERE '+where+' LIMIT '+str(limit+1),params).fetchall()
        if len(result)>limit:raise SessionStoreError('Office resume history exceeds safe bounds')
        return [dict(zip(names,tuple(row))) for row in result]
    sessions=rows('v2_sessions','id,root,profile,agent,parent_id,status','id=? OR parent_id=?',(session_id,session_id),65,16384)
    if len(sessions)>65 or not any(row['id']==session_id for row in sessions):raise SessionStoreError('Office resume session unavailable')
    result=[]
    total=0
    for row in sessions:
        sid=_identifier(row['id'])
        if sid!=session_id and connection.execute('SELECT 1 FROM v2_sessions WHERE parent_id=? LIMIT 1',(sid,)).fetchone():
            raise SessionStoreError('Nested child resume is unsupported')
        item={'session':row}
        for name,columns in (
            ('attempts','generation,nonce,binding,state'),
            ('actions','action_id,generation,kind,call_id,state,message_seq,binding,runtime_hash'),
            ('messages','seq,body'),('events','seq,kind,payload')):
            item[name]=rows('v2_'+name,columns,'session_id=?',(sid,))
            total+=sum(sum(len(str(value).encode('utf-8')) for value in entry.values()) for entry in item[name])
            if total>16*1024*1024:raise SessionStoreError('Office resume history exceeds safe bounds')
        result.append(item)
    return result


def read_office_resume_snapshot(path, session_id):
    """Existing private v2 DB only; never creates or migrates a database."""
    path=Path(path)
    validate_private_directory(path.parent)
    validate_private_file(path)
    before=path.lstat()
    if path.resolve()!=path:raise SessionStoreError('Office resume database path is redirected')
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)
    deadline=time.monotonic()+2
    try:
        db.set_progress_handler(lambda: int(time.monotonic()>deadline),1000)
        db.execute('BEGIN')
        result=office_resume_snapshot(db,session_id)
        after=path.lstat()
        if (before.st_dev,before.st_ino)!=(after.st_dev,after.st_ino):raise SessionStoreError('Office resume database changed')
        return result
    except sqlite3.Error:
        raise SessionStoreError('Office resume state unavailable') from None
    finally:db.close()


def office_resume_snapshot(connection, session_id):
    deadline=time.monotonic()+2
    connection.set_progress_handler(lambda: int(time.monotonic()>deadline),1000)
    try:return _office_resume_snapshot(connection,session_id)
    except sqlite3.Error:raise SessionStoreError('Office resume state unavailable') from None
    finally:connection.set_progress_handler(None,0)
