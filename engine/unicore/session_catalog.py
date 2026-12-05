"""Bounded read-only picker metadata; selections are NOT execution authority."""
from . import platform_compat
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import errno
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import unicodedata
import weakref

from .status import metadata_tables

MAX_DB = 256 * 1024 * 1024 * 1024
MAX_PAGES = 32
_ISSUED_CURSORS = weakref.WeakSet()
_ISSUED_PROOFS = weakref.WeakSet()


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class SessionSelection:
    database: str
    device: int
    inode: int
    project: str
    session_id: str
    fingerprint: str


@dataclass(frozen=True)
class SessionRow:
    session_id: str
    project: str
    status: str
    created_at: str
    updated_at: str
    classification: str
    availability: str
    reason: str
    selection: SessionSelection | None
    label: str | None = None
    label_revision: int = 0
    label_sequence: int = 0
    label_digest: str = ''
    messages: int = -1          # the last message number; 0 — a launch that never got a message (hidden in /sessions)
    recoverable: bool = False   # interrupted mid-turn (crash/kill): opens here, then /recover runs


@dataclass(frozen=True, eq=False)
class CatalogCursor:
    """Process-local issued pagination boundary, NEVER execution authority."""
    database: str
    device: int
    inode: int
    project: str
    boundary: SessionRow
    limit: int
    page_number: int
    query: str = ''


@dataclass(frozen=True)
class CatalogPage:
    rows: tuple[SessionRow, ...]
    truncated: bool = False
    empty: bool = False
    next_cursor: CatalogCursor | None = None
    page_number: int = 1
    limit_reached: bool = False


def _text(value, maximum):
    if (not isinstance(value, str) or not value or len(value.encode('utf-8', errors='replace')) > maximum
            or any(unicodedata.category(c).startswith('C') for c in value)):
        raise CatalogError('Invalid session metadata; no selection available.')
    return value


def _ordinary_scope(path):
    from .managed_workspace import scope_for
    if scope_for(path) is not None:
        raise CatalogError('Managed session navigation requires an explicit host launch.')


def _project(project):
    _ordinary_scope(project)
    p = Path(project).expanduser().resolve(strict=True)
    if not p.is_dir():
        raise CatalogError('Project must be an existing directory.')
    return _text(str(p), 4096)


def _path(state_dir):
    p = Path(state_dir).expanduser().absolute() / 'sessions.sqlite3'
    # Do not follow a substituted parent or a symlink database.
    for item in reversed((p, *p.parents)):
        try:
            info = item.lstat()
        except FileNotFoundError:
            return p, None
        if stat.S_ISLNK(info.st_mode):
            raise CatalogError('Session database paths must not contain symlinks.')
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_DB:
        raise CatalogError('Session database must be a bounded regular file.')
    return p, info


def _sidecars(path, wait=3.0, journal=True):
    # little instead of failing the list at once (29.11: «Cannot safely read session catalog» on Продолжить).
    end = time.monotonic() + wait
    # After reading (journal=False): our shared lock kept the read consistent; a writer that started meanwhile
    # waits for us, so its -journal is no reason to throw the list away.
    while any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm') + (('-journal',) if journal else ())):
        if time.monotonic() >= end:
            raise CatalogError('Session catalog unavailable while database sidecars exist.')
        time.sleep(0.05)


@contextmanager
def _open(state_dir):
    _ordinary_scope(state_dir)
    path, info = _path(state_dir)
    if info is None:
        yield path, None, None
        return
    _sidecars(path)
    descriptor = os.open(path,os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK)
    try:
        opened=os.fstat(descriptor)
        if (opened.st_dev,opened.st_ino)!=(info.st_dev,info.st_ino) or not stat.S_ISREG(opened.st_mode):
            raise CatalogError('Session database changed before header inspection.')
        header=os.read(descriptor,100)
        if len(header)!=100 or header[:16]!=b'SQLite format 3\0' or header[18:20]!=b'\x01\x01':
            raise CatalogError('Catalog requires a closed rollback-journal SQLite database.')
    finally:
        os.close(descriptor)
    db = None
    try:
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
        current = path.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise CatalogError('Session database changed while opening.')
        _sidecars(path)
        start = time.monotonic()
        ticks = [0]
        def bounded():
            ticks[0] += 1
            return ticks[0] > 200000 or time.monotonic() - start > 8
        db.set_progress_handler(bounded, 1000)
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        tables = metadata_tables(db)
        if tables[0] != 'v2_sessions':
            raise CatalogError('Legacy catalog requires an explicit upgrade outside the picker.')
        yield path, info, db
        current = path.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise CatalogError('Session database changed during reading.')
        _sidecars(path, wait=0, journal=False)
    except (sqlite3.Error, OSError) as exc:
        raise CatalogError('Cannot safely read session catalog.') from exc
    finally:
        if db is not None:
            db.close()


def _office_sidecar(path, sid):
    directory = path.parent / 'artifacts' / sid
    for item in (path.parent / 'artifacts', directory):
        if item.is_symlink():
            return True
    return os.path.lexists(directory / 'office.json')


def _rows(db, path, info, project, limit, sid=None, after=None, search=''):
    from . import session_labels as labels
    fields = ('id', 'root', 'agent', 'parent_id', 'status', 'created_at', 'updated_at')
    columns = ','.join('substr('+key+',1,4097)' for key in fields)
    query = 'SELECT '+columns+' FROM v2_sessions WHERE root=?'
    params = [project]
    if sid is not None:
        query += ' AND id=?'; params.append(sid)
    if search:
        # Strict, bounded latest-label projection; SQL matches BEFORE LIMIT.
        def matches(sid, root, payload, size):
            value=labels.parse(payload,size,sid,root)
            return int(search in (sid+' '+(value.label or '')).casefold())
        def invalid():raise CatalogError('Invalid bounded session metadata; search not completed.')
        db.create_function('session_label_matches',4,matches)
        db.create_function('session_metadata_invalid',0,invalid)
        payload="(SELECT CASE WHEN length(CAST(e.payload AS BLOB))<="+str(labels.MAX_EVENT)+" THEN e.payload END FROM v2_events e WHERE e.session_id=v2_sessions.id AND e.kind='session.label.changed' ORDER BY e.seq DESC LIMIT 1)"
        size="(SELECT length(CAST(e.payload AS BLOB)) FROM v2_events e WHERE e.session_id=v2_sessions.id AND e.kind='session.label.changed' ORDER BY e.seq DESC LIMIT 1)"
        query += " AND CASE WHEN root=? THEN CASE WHEN typeof(id)='text' AND length(CAST(id AS BLOB))=32 AND id NOT GLOB '*[^0-9a-f]*' THEN session_label_matches(id,root,"+payload+','+size+") ELSE session_metadata_invalid() END ELSE 0 END=1"
        params.append(project)
    if after is not None:
        query += ' AND (updated_at<? OR (updated_at=? AND id>?))'
        params.extend((after.updated_at, after.updated_at, after.session_id))
    query += ' ORDER BY updated_at DESC,id ASC LIMIT ?'; params.append(limit)
    result = []
    for values in db.execute(query, params).fetchall():
        row = dict(zip(fields, values))
        for key, value in row.items():
            if key != 'parent_id' or value is not None:
                _text(value, 4096 if key == 'root' else 256)
        if not re.fullmatch('[0-9a-f]{32}', row['id']):
            raise CatalogError('Invalid session identifier.')
        if row['root'] != project:
            raise CatalogError('Session project changed.')
        sid = row['id']
        # Only scalar classification evidence leaves SQLite, never raw event data.
        policy = db.execute("""SELECT CASE WHEN length(payload)<=16384 AND json_valid(payload)
            THEN CASE WHEN json_extract(payload,'$.schema_version')=1
             AND json_extract(payload,'$.source.origin') IN ('general','legacy_unclassified')
             AND json_type(payload,'$.source.office_binding')='null' THEN 1 ELSE 0 END ELSE 0 END
            FROM v2_events WHERE session_id=? AND kind='execution.policy' ORDER BY seq DESC LIMIT 1""", (sid,)).fetchone()
        managed = db.execute("SELECT 1 FROM v2_events WHERE session_id=? AND kind IN ('managed.scope','managed.office_claim','managed.office_runtime','managed.office_resume_binding') LIMIT 1", (sid,)).fetchone()
        active = db.execute("SELECT 1 FROM v2_attempts WHERE session_id=? AND state='active' LIMIT 1", (sid,)).fetchone()
        unresolved = db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND state NOT IN ('completed','closed_without_execution') LIMIT 1", (sid,)).fetchone()
        child_boundary = db.execute("""SELECT 1 FROM v2_sessions child WHERE child.parent_id=? AND
            (child.status!='completed' OR EXISTS(SELECT 1 FROM v2_sessions nested WHERE nested.parent_id=child.id)
            OR EXISTS(SELECT 1 FROM v2_attempts a WHERE a.session_id=child.id AND a.state='active')
            OR EXISTS(SELECT 1 FROM v2_actions a WHERE a.session_id=child.id AND a.state NOT IN ('completed','closed_without_execution'))) LIMIT 1""", (sid,)).fetchone()
        maxima = tuple(db.execute('SELECT coalesce(max(seq),0) FROM '+table+' WHERE session_id=?', (sid,)).fetchone()[0]
                       for table in ('v2_messages','v2_events','v2_actions'))
        attempt = db.execute('SELECT generation,state FROM v2_attempts WHERE session_id=? ORDER BY generation DESC LIMIT 1',(sid,)).fetchone()
        classification = 'ordinary'
        reason = ''
        recoverable = False
        if row['parent_id'] is not None:
            classification, reason = 'child', 'Child sessions are not selectable.'
        elif managed or row['agent'].startswith('[unicore] Office ') or _office_sidecar(path, sid):
            classification, reason = 'managed_or_office', 'Use the explicit project-bound host launch.'
        elif row['agent'] != 'Alpha' or policy != (1,):
            classification, reason = 'unknown', 'Session source classification is unverified.'
        elif db.execute('SELECT 1 FROM v2_sessions WHERE parent_id=? LIMIT 1',(sid,)).fetchone() or child_boundary:
            reason = 'Sessions with child workers require the explicit recovery/resume workflow.'
        elif row['status'] != 'completed' or active or unresolved:
            # A plain single-agent session interrupted mid-turn (a native crash, a kill): it opens here and the
            # normal /recover flow runs, exactly as resume-latest does on startup. Before this it was refused, so a
            # crashed session could not be reopened at all — /resume fell back to an older one and /sessions said
            # against a session that is genuinely live in another window.
            recoverable = True
        label_state,_ = labels.read(db,sid)
        evidence = [row, maxima, attempt, bool(active), bool(unresolved), bool(child_boundary), classification, reason,
                    recoverable, label_state.label,label_state.revision,label_state.sequence,label_state.digest]
        fingerprint = hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
        selection = None if reason else SessionSelection(str(path),info.st_dev,info.st_ino,project,sid,fingerprint)
        result.append(SessionRow(sid, project, row['status'],row['created_at'],row['updated_at'],classification,
                                 'unavailable' if reason else 'selectable',reason,selection,
                                 label_state.label,label_state.revision,label_state.sequence,label_state.digest,
                                 int(maxima[0] or 0), recoverable))
    return result


def discover_sessions(state_dir, *, project, limit=32, cursor=None, query=''):
    from .session_labels import text
    try:query=text(query,query=True)
    except ValueError:raise CatalogError('Invalid metadata query; search was not completed.') from None
    """One bounded live page. No full crawl, historical snapshot or authorization."""
    if type(limit) is not int or not 1 <= limit <= 32:
        raise CatalogError('Catalog limit must be between 1 and 32.')
    if cursor is not None and (type(cursor) is not CatalogCursor or cursor not in _ISSUED_CURSORS):
        raise CatalogError('Invalid catalog cursor; refresh the catalog.')
    project = _project(project)
    with _open(state_dir) as (path, info, db):
        if db is None:
            if cursor is not None:raise CatalogError('Catalog changed; refresh the catalog.')
            return CatalogPage((), empty=True)
        number = 1
        boundary = None
        if cursor is not None:
            if ((str(path),info.st_dev,info.st_ino,project,limit,query) !=
                    (cursor.database,cursor.device,cursor.inode,cursor.project,cursor.limit,cursor.query)
                    or type(cursor.page_number) is not int or not 2 <= cursor.page_number <= MAX_PAGES):
                raise CatalogError('Catalog scope changed; refresh the catalog.')
            current = _rows(db,path,info,project,1,sid=cursor.boundary.session_id)
            if len(current) != 1 or current[0] != cursor.boundary:
                raise CatalogError('Catalog boundary changed; refresh the catalog.')
            number, boundary = cursor.page_number, cursor.boundary
        rows = _rows(db,path,info,project,limit+1,after=boundary,search=query)
        visible = tuple(rows[:limit]); more = len(rows)>limit; following = None
        capped = more and number >= MAX_PAGES
        if more and not capped:
            following = CatalogCursor(str(path),info.st_dev,info.st_ino,project,visible[-1],limit,number+1,query)
            _ISSUED_CURSORS.add(following)
        return CatalogPage(visible,more,not rows,following,number,capped)


def validate_selection(state_dir, selection, *, project):
    """Re-read only. Caller MUST still perform authoritative setup checks under lease."""
    if type(selection) is not SessionSelection or not re.fullmatch('[0-9a-f]{32}',selection.session_id):
        raise CatalogError('Invalid session selection.')
    project = _project(project)
    with _open(state_dir) as (path, info, db):
        if db is None or (str(path),info.st_dev,info.st_ino,project) != (selection.database,selection.device,selection.inode,selection.project):
            raise CatalogError('Session selection scope changed.')
        rows = _rows(db,path,info,project,1,selection.session_id)
        if len(rows)!=1 or rows[0].selection != selection:
            raise CatalogError('Session selection changed; reopen the picker.')
        return selection


def _private_snapshot(db, sid):
    """Explicit selection only; return a digest, never the saved credentials."""
    row = db.execute('SELECT length(CAST(profile AS BLOB)),CASE WHEN length(CAST(profile AS BLOB))<=16384 THEN profile END FROM v2_sessions WHERE id=?',(sid,)).fetchone()
    if row is None or type(row[0]) is not int or row[0] > 16384:
        raise CatalogError('Selected profile exceeds safe bounds.')
    # SELECT bounds must precede materializing profile bytes.
    profile = row[1]
    if not isinstance(profile,str):raise CatalogError('Selected profile is invalid.')
    evidence = [profile]
    for kind,limit in (('execution.policy',1),('verification.spec_binding',2)):
        records=db.execute('''SELECT seq,length(CAST(payload AS BLOB)),
            CASE WHEN length(CAST(payload AS BLOB))<=16384 THEN payload END
            FROM v2_events WHERE session_id=? AND kind=? ORDER BY seq DESC LIMIT ?''',(sid,kind,limit)).fetchall()
        if kind=='verification.spec_binding' and len(records)>1:
            raise CatalogError('Selected checker binding is ambiguous.')
        for seq,size,payload in records:
            if type(size) is not int or size>16384 or not isinstance(payload,str):
                raise CatalogError('Selected binding exceeds safe bounds.')
            try:json.loads(payload)
            except (ValueError,RecursionError):raise CatalogError('Selected binding is invalid.') from None
        evidence.append([tuple(r) for r in records])
    return hashlib.sha256(json.dumps(evidence,ensure_ascii=True,separators=(',',':')).encode()).hexdigest()


class SetupProof:
    """Private, process-local consistency proof. Not permission or an execution grant."""
    def __init__(self, selection, descriptor, lock_path, lock_identity, private_digest):
        self._selection=selection
        self._descriptor=descriptor
        self._lock_path=lock_path
        self._lock_identity=lock_identity
        self._private_digest=private_digest
        self._active=True

    def _check_lock(self, descriptor):
        if self not in _ISSUED_PROOFS:
            raise CatalogError('Unissued selection proof.')
        info=os.fstat(descriptor);current=self._lock_path.lstat()
        if (not stat.S_ISREG(current.st_mode) or (info.st_dev,info.st_ino)!=self._lock_identity
                or (current.st_dev,current.st_ino)!=self._lock_identity):
            raise CatalogError('Selected session lock identity changed.')

    def _fresh(self):
        s=self._selection
        if _project(s.project)!=s.project:
            raise CatalogError('Selected project scope changed.')
        with _open(Path(s.database).parent) as (path,info,db):
            if db is None or (info.st_dev,info.st_ino)!=(s.device,s.inode):
                raise CatalogError('Selected database identity changed.')
            rows=_rows(db,path,info,s.project,1,s.session_id)
            if len(rows)!=1 or rows[0].selection!=s or _private_snapshot(db,s.session_id)!=self._private_digest:
                raise CatalogError('Selected session or its bindings changed.')

    def _validate_open_path(self,path):
        if not self._active or str(path)!=self._selection.database:
            raise CatalogError('Selected store requires its active setup guard.')
        self._check_lock(self._descriptor);self._fresh()

    def validate(self,store,*,lease=None):
        if str(store.path)!=self._selection.database:
            raise CatalogError('Selected store scope differs.')
        if lease is None:
            if not self._active:raise CatalogError('Selected setup guard is no longer held.')
            descriptor=self._descriptor
        else:
            from .attempts import assert_lease
            assert_lease(store,lease)
            if lease.session_id!=self._selection.session_id:
                raise CatalogError('Selected session lease differs.')
            descriptor=lease.descriptor
        self._check_lock(descriptor);self._fresh()


@contextmanager
def selection_setup_guard(state_dir,selection,*,project):
    """Explicit selection only. Hold the same existing lock used by SessionStore.lease."""
    # Windows: the same lock sessions.lease takes (msvcrt on the first byte, platform_compat.lock); there are no
    # owner or mode bits to check there (st_uid is 0, st_mode says nothing about other users).
    windows=platform_compat.IS_WINDOWS
    from .sessions import SessionBusyError
    validate_selection(state_dir,selection,project=project)
    directory=Path(selection.database).parent/(Path(selection.database).name+'.leases')
    lock=directory/(selection.session_id+'.lock')
    descriptor=None;held=False;proof=None
    try:
        info=directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=platform_compat.getuid() or (not windows and info.st_mode & 0o077):
            raise CatalogError('Selected lease directory is unavailable or unsafe.')
        descriptor=os.open(lock,(os.O_RDWR|getattr(os,'O_BINARY',0)) if windows else (os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0)))
        info=os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=platform_compat.getuid() or info.st_nlink!=1 or (not windows and info.st_mode & 0o077):
            raise CatalogError('Selected lease file is unavailable or unsafe.')
        try:platform_compat.lock(descriptor,exclusive=True,blocking=False)
        except BlockingIOError as exc:
            raise SessionBusyError('Selected session lease is held by another owner') from exc
        except OSError as exc:
            if exc.errno in (errno.EACCES,errno.EAGAIN):
                raise SessionBusyError('Selected session lease is held by another owner') from exc
            raise CatalogError('Selected session lease is unavailable.') from exc
        held=True
        with _open(state_dir) as (path,dbinfo,db):
            if db is None or (dbinfo.st_dev,dbinfo.st_ino)!=(selection.device,selection.inode):
                raise CatalogError('Selected database changed.')
            rows=_rows(db,path,dbinfo,selection.project,1,selection.session_id)
            if len(rows)!=1 or rows[0].selection!=selection:raise CatalogError('Selected session changed.')
            private_digest=_private_snapshot(db,selection.session_id)
        proof=SetupProof(selection,descriptor,lock,(info.st_dev,info.st_ino),private_digest)
        _ISSUED_PROOFS.add(proof)
        proof._check_lock(descriptor)
        yield proof
    except OSError as exc:
        raise CatalogError('Cannot acquire existing selected-session guard.') from exc
    finally:
        if proof is not None:proof._active=False
        if descriptor is not None:
            if held:platform_compat.unlock(descriptor)
            os.close(descriptor)
