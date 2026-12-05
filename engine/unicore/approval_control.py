"""Experimental v2 create-only approvals. Not wired to any CLI or production runner.

The caller must supply an isolated disposable worktree and an OS boundary. This
module is a trusted-host control primitive, not an OS sandbox or an authorization
source. Same-user malicious rename races require an external OS boundary.
"""
from . import platform_compat
import hashlib
from functools import wraps
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
from .db_lock import locked
import time
import uuid

from .tools import EXCLUDED
from .sessions import validate_private_directory, validate_private_file

_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$')
_HEX = re.compile(r'^[0-9a-f]{32}$')
MAX_CONTENT_BYTES = 16384
MAX_LINE_BYTES = 65536


class ApprovalError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def parse_decision(line):
    if not isinstance(line, bytes) or len(line) > MAX_LINE_BYTES or not line.endswith(b'\n'):
        raise ApprovalError('Invalid decision frame')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ApprovalError('Duplicate JSON key')
            result[key] = value
        return result
    try:
        value = json.loads(line.decode('utf-8'), object_pairs_hook=pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ApprovalError('Invalid JSON constant')))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ApprovalError('Invalid JSON decision') from exc
    return value


def identity(fd):
    value = os.fstat(fd)
    return [value.st_dev, value.st_ino]


class ApprovalLedger:
    """CAS transitions commit before external execution; no implicit replay."""
    def __init__(self, path):
        self.path = Path(path).absolute()
        validate_private_directory(self.path.parent)
        for suffix in ('', '-journal', '-wal', '-shm'):
            validate_private_file(Path(str(self.path) + suffix))
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | platform_compat.O_NOFOLLOW, 0o600)
        try:
            validate_private_file(self.path, fd)
            platform_compat.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        lock_path = Path(str(self.path) + '.lock')
        validate_private_file(lock_path)
        self.lease_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | platform_compat.O_NOFOLLOW, 0o600)
        try:
            validate_private_file(lock_path,self.lease_fd)
            platform_compat.lock(self.lease_fd, blocking=False)
        except BaseException:
            os.close(self.lease_fd)
            raise
        self.db = None
        self.lock = threading.RLock()
        try:
            self.db = locked(sqlite3.connect(self.path, check_same_thread=False), self)
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('''CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY, tuple_key TEXT UNIQUE NOT NULL,
                request TEXT NOT NULL, deadline REAL NOT NULL, session_id TEXT NOT NULL,
                state TEXT NOT NULL, decision TEXT, reason TEXT, result TEXT)''')
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON approvals(session_id) WHERE state IN ('pending','decided')")
            self.db.execute('CREATE TABLE IF NOT EXISTS attempts (session_id TEXT, request_id TEXT, binding_id TEXT NOT NULL, root TEXT NOT NULL, PRIMARY KEY(session_id,request_id))')
            self.db.commit()
        except BaseException:
            self.close()
            raise

    def begin_attempt(self, ids, root):
        with self.lock, self.db:
            rows = self.db.execute('SELECT binding_id,root FROM attempts WHERE session_id=?', (ids['session_id'],)).fetchall()
            if any(row != (ids['binding_id'], str(root)) for row in rows):
                raise ApprovalError('Session binding changed')
            self.db.execute('INSERT INTO attempts VALUES(?,?,?,?)', (ids['session_id'],ids['request_id'],ids['binding_id'],str(root)))
            self.db.execute("UPDATE approvals SET state=CASE WHEN state='consumed' THEN 'uncertain' ELSE 'denied' END, reason='new_attempt' WHERE session_id=? AND state IN ('pending','decided','consumed')", (ids['session_id'],))

    def close(self):
        with self.lock:
            try:
                if self.db is not None:
                    self.db.close()
            finally:
                self.db = None
                if self.lease_fd is not None:
                    os.close(self.lease_fd)
                    self.lease_fd = None

    def get(self, approval_id):
        with self.lock:
            row = self.db.execute('SELECT request,deadline,state,decision,reason,result FROM approvals WHERE id=?', (approval_id,)).fetchone()
        if row is None:
            raise ApprovalError('Unknown approval')
        return dict(request=json.loads(row[0]), deadline=row[1], state=row[2], decision=row[3], reason=row[4], result=json.loads(row[5]) if row[5] else None)

    def insert(self, request, deadline):
        key = canonical([request[k] for k in ('binding_id','request_id','session_id','call_id')])
        with self.lock, self.db:
            self.db.execute('INSERT INTO approvals(id,tuple_key,request,deadline,state,session_id) VALUES(?,?,?,?,?,?)',
                            (request['approval_id'],key,canonical(request),deadline,'pending',request['session_id']))

    def transition(self, approval_id, before, after, *, decision=None, reason=None, result=None):
        with self.lock, self.db:
            cursor = self.db.execute('UPDATE approvals SET state=?,decision=COALESCE(?,decision),reason=COALESCE(?,reason),result=COALESCE(?,result) WHERE id=? AND state=?',
                                    (after,decision,reason,canonical(result) if result is not None else None,approval_id,before))
            return cursor.rowcount == 1


def serialized(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        with self.ledger.lock:
            return method(self, *args, **kwargs)
    return invoke


class CreateOnlyController:
    def __init__(self, root, ledger, *, binding_id, request_id, session_id, disposable=False, clock=time.time, cancel_event=None, monotonic=time.monotonic):
        if disposable is not True or os.name != 'posix':
            raise ApprovalError('Requires explicit disposable POSIX worktree')
        self.root = Path(root).absolute()
        if self.root != self.root.resolve(strict=True):
            raise ApprovalError('Canonical root required')
        validate_private_directory(self.root)
        state = ledger.path.parent.resolve()
        if state == self.root or state in self.root.parents or self.root in state.parents:
            raise ApprovalError('State and worktree must be disjoint')
        if not all(isinstance(v,str) and _ID.fullmatch(v) for v in (binding_id,request_id)) or not isinstance(session_id,str) or not _HEX.fullmatch(session_id):
            raise ApprovalError('Invalid identity')
        self.ids = dict(binding_id=binding_id, request_id=request_id, session_id=session_id)
        self.ledger = ledger
        self.clock = clock
        self.monotonic = monotonic
        self.deadlines = {}
        self.revoked = False
        self.cancel = cancel_event or threading.Event()
        self.root_fd = os.open(self.root, os.O_RDONLY | platform_compat.O_DIRECTORY | platform_compat.O_NOFOLLOW)
        self.root_identity = identity(self.root_fd)
        try:
            ledger.begin_attempt(self.ids,canonical(dict(path=str(self.root),identity=self.root_identity)))
        except BaseException:
            os.close(self.root_fd)
            raise
        self.lock = threading.RLock()

    @serialized
    def close(self):
        if self.root_fd is None:
            return
        self.cancel.set()
        self.abort('disconnect')
        os.close(self.root_fd)
        self.root_fd = None

    def _active(self):
        if self.root_fd is None or self.revoked:
            raise ApprovalError('Controller closed or revoked')
        with self.ledger.lock:
            row=self.ledger.db.execute('SELECT request_id FROM attempts WHERE session_id=? ORDER BY rowid DESC LIMIT 1',(self.ids['session_id'],)).fetchone()
        if row is None or row[0] != self.ids['request_id']:
            raise ApprovalError('Attempt retired')

    def _parent(self, path):
        if not isinstance(path,str) or not path or path.startswith('/') or '\\' in path or '\x00' in path:
            raise ApprovalError('Invalid relative path')
        parts = path.split('/')
        if any(p in ('','.','..') or p.startswith('.') or p in EXCLUDED or p.lower() in ('config','secrets','credentials') for p in parts):
            raise ApprovalError('Invalid relative path')
        # Root path must still name the same root, not merely a held detached fd.
        if [self.root.stat().st_dev,self.root.stat().st_ino] != self.root_identity or self.root.is_symlink():
            raise ApprovalError('Root identity changed')
        fd = os.dup(self.root_fd)
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, os.O_RDONLY | platform_compat.O_DIRECTORY | platform_compat.O_NOFOLLOW, dir_fd=fd)
                os.close(fd); fd = next_fd
            try:
                os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return fd, parts[-1]
            raise ApprovalError('Target must not exist')
        except BaseException:
            os.close(fd)
            raise

    @serialized
    def prepare(self, call_id, path, content, *, timeout=60):
        self._active()
        if self.cancel.is_set():
            raise ApprovalError('Cancelled')
        if not isinstance(call_id,str) or not _ID.fullmatch(call_id):
            raise ApprovalError('Invalid call ID')
        if not isinstance(content,str) or len(content.encode('utf-8')) > MAX_CONTENT_BYTES:
            raise ApprovalError('Content exceeds full preview limit')
        if not isinstance(timeout,(int,float)) or isinstance(timeout,bool) or not math.isfinite(timeout) or not 0 < timeout <= 300:
            raise ApprovalError('Invalid timeout')
        fd, _ = self._parent(path)
        try:
            precondition = dict(absent=True, root_identity=self.root_identity, parent_identity=identity(fd))
        finally:
            os.close(fd)
        deadline = self.clock() + timeout
        request = dict(deadline=deadline, schema_version=2, type='alpha.approval_requested', **self.ids,
                       approval_id=uuid.uuid4().hex, call_id=call_id,
                       preview=dict(operation='write_file',path=path,content=content,bytes=len(content.encode('utf-8'))),
                       precondition=precondition)
        request['digest'] = hashlib.sha256(canonical(request).encode('utf-8')).hexdigest()
        if len((canonical(request)+'\n').encode('utf-8')) > MAX_LINE_BYTES:
            raise ApprovalError('Serialized full preview exceeds limit')
        self.ledger.insert(request,deadline)
        self.deadlines[request['approval_id']] = self.monotonic() + timeout
        return request

    def receive(self, line):
        try:
            return self.decide(parse_decision(line))
        except (ApprovalError, TypeError, sqlite3.Error):
            self.abort('invalid_input')
            raise

    @serialized
    def decide(self, message):
        try:
            return self._decide(message)
        except (ApprovalError, TypeError, sqlite3.Error):
            self.abort('invalid_input')
            raise

    def _decide(self, message):
        self._active()
        if self.cancel.is_set():
            raise ApprovalError('Cancelled')
        fields = {'schema_version','type','binding_id','request_id','session_id','call_id','approval_id','digest','decision'}
        if (not isinstance(message,dict) or set(message) != fields
                or type(message.get('schema_version')) is not int
                or any(not isinstance(message.get(k),str) for k in fields - {'schema_version'})):
            raise ApprovalError('Malformed decision')
        row = self.ledger.get(message['approval_id']); request = row['request']
        if message['schema_version'] != 2 or message['type'] != 'alpha.approval_decision' or message['decision'] not in ('allow','deny'):
            raise ApprovalError('Malformed decision')
        if any(message[k] != request[k] for k in ('binding_id','request_id','session_id','call_id','approval_id','digest')) or any(request[k] != v for k,v in self.ids.items()):
            raise ApprovalError('Decision identity mismatch')
        if self.clock() >= row['deadline'] or self.monotonic() >= self.deadlines.get(request['approval_id'],float('-inf')):
            self.ledger.transition(message['approval_id'],'pending','denied',decision='deny',reason='timeout')
            return False
        if not self.ledger.transition(message['approval_id'],'pending','decided',decision=message['decision']):
            raise ApprovalError('Approval is not pending')
        if message['decision'] == 'deny':
            self.ledger.transition(message['approval_id'],'decided','denied')
        return True

    @serialized
    def abort(self, reason='disconnect'):
        if reason not in ('disconnect','timeout','cancel','invalid_input'):
            raise ApprovalError('Invalid abort reason')
        self.revoked = True
        self.cancel.set()
        with self.ledger.lock:
            rows = self.ledger.db.execute("SELECT id,request,state FROM approvals WHERE state IN ('pending','decided')").fetchall()
        for approval_id, raw, state in rows:
            request=json.loads(raw)
            if all(request[k] == v for k,v in self.ids.items()):
                self.ledger.transition(approval_id,state,'denied',decision='deny',reason=reason)

    @serialized
    def recover(self):
        # Only on exclusive startup after the old process is known dead.
        with self.ledger.lock:
            rows=self.ledger.db.execute("SELECT id,state,request FROM approvals WHERE state IN ('pending','decided','consumed')").fetchall()
        for approval_id,state,raw in rows:
            if not all(json.loads(raw)[k] == v for k,v in self.ids.items()):
                continue
            self.ledger.transition(approval_id,state,'uncertain' if state=='consumed' else 'denied',decision='deny' if state!='consumed' else None,reason='recovery')

    def consume_and_create(self, approval_id):
        with self.ledger.lock:
            self._active()
            row=self.ledger.get(approval_id); request=row['request']
            if any(request[k] != v for k,v in self.ids.items()) or row['state'] != 'decided' or row['decision'] != 'allow':
                raise ApprovalError('No matching unused approval')
            if self.clock() >= row['deadline'] or self.monotonic() >= self.deadlines.get(request['approval_id'],float('-inf')):
                self.ledger.transition(approval_id,'decided','denied',decision='deny',reason='timeout')
                raise ApprovalError('Approval expired')
            if self.cancel.is_set():
                self.abort('cancel')
                raise ApprovalError('Cancelled')
            try:
                fd,name=self._parent(request['preview']['path'])
            except (ApprovalError,OSError):
                self.ledger.transition(approval_id,'decided','denied',decision='deny',reason='precondition_changed')
                raise
            try:
                if identity(fd) != request['precondition']['parent_identity'] or self.root_identity != request['precondition']['root_identity']:
                    self.ledger.transition(approval_id,'decided','denied',decision='deny',reason='precondition_changed')
                    raise ApprovalError('Parent identity changed')
                if not self.ledger.transition(approval_id,'decided','consumed'):
                    raise ApprovalError('Approval already consumed')
                try:
                    if self.cancel.is_set():
                        raise ApprovalError('Cancelled after consume')
                    handle=os.open(name,os.O_WRONLY | os.O_CREAT | os.O_EXCL | platform_compat.O_NOFOLLOW,0o600,dir_fd=fd)
                    with os.fdopen(handle,'wb') as stream:
                        stream.write(request['preview']['content'].encode('utf-8'))
                        stream.flush(); os.fsync(stream.fileno())
                    os.fsync(fd)
                    result=dict(path=request['preview']['path'],bytes=request['preview']['bytes'])
                    if not self.ledger.transition(approval_id,'consumed','completed',result=result):
                        raise ApprovalError('Completion persistence failed; outcome uncertain')
                    return result
                except BaseException:
                    self.ledger.transition(approval_id,'consumed','uncertain',reason='execution_interrupted')
                    raise
            finally:
                os.close(fd)
