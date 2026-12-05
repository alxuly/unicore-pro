"""Explicit historical text import, never Office resume or state migration.

Only a standalone captured DELETE-mode v2 database is read. Source SQLite is
never opened. The old namespace/database is not changed, checkpointed or adopted.
"""
from . import platform_compat
from contextlib import contextmanager
from dataclasses import dataclass, asdict
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import unicodedata

from .context_import import ImportPreview, preview_records
from .managed_workspace import open_managed_layout

MAX_DATABASE_BYTES=32*1024*1024
MAX_ROW_BYTES=128*1024
MAX_MESSAGE_BYTES=2*1024*1024
MAX_MESSAGES=2000

class OldOfficeContextError(ValueError):
    # Raised only in local preparation/guard BEFORE Agent records a new prompt.
    prompt_not_persisted=True

def _error():return OldOfficeContextError('Historical Office context is unavailable; no source was changed or replayed')
def _json(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode()
def _sha(data):return hashlib.sha256(data).hexdigest()

def _identity(contract,store,session_id,source_binding=None):
    layout=contract.layout
    if contract.session_id!=session_id or not isinstance(session_id,str) or not re.fullmatch('[0-9a-f]{32}',session_id) or not store.private_files or Path(store.path)!=layout.state/'sessions.sqlite3':raise _error()
    from .sessions import office_resume_snapshot
    from .managed_office import _decoded,_one
    with store._lock:
        snapshot=office_resume_snapshot(store._db,session_id)
        parent=next((item for item in snapshot if item['session']['id']==session_id),None)
        if parent is None:raise _error()
        seal=_one(_decoded(parent)[0],'managed.office_resume_binding')
        if set(seal)!={'schema_version','binding','runtime','source_identity','verification_identity'} or seal['schema_version']!=1:raise _error()
    source=seal.get('source_identity');checker=seal.get('verification_identity')
    if not isinstance(source,dict):raise _error()
    published=None
    if source_binding is not None:
        source_binding.validate_current()
        if source_binding.identity()!=source:raise _error()
        published=source_binding.public_view().get('published_model')
        if published is not None and (not isinstance(published,str) or len(published)>256 or any(unicodedata.category(c).startswith('C') for c in published)):raise _error()
    elif source.get('source')=='host':
        raise OldOfficeContextError('Current published-model binding is required for this recipient')
    return {'schema_version':1,'namespace_id':layout.namespace_id,'registry_sha256':layout.registry_sha256,
            'target_session_id':session_id,'project':str(layout.project),'launch_id':contract.nonce,
            'owner_id':contract.owner_id,'generation':contract.generation,
            'profile_sha256':_sha(_json(asdict(contract.profile))),
            'source_identity_sha256':_sha(_json(source)),'checker_identity_sha256':_sha(_json(checker)),
            'published_model':published,'protocol':'chat_completions_compatible',
            'recipient_route':contract.profile.model,'recipient_kind':'HOST Office configured route, not loaded-model attestation'}

def _target_empty(contract,store,session_id,lease):
    from .attempts import assert_lease
    from .sessions import office_resume_snapshot
    from .managed_office import _decoded,_one,_resume_runtime
    if lease.session_id!=session_id:raise _error()
    assert_lease(store,lease)
    contract.validate()
    with store._lock:
        snapshot=office_resume_snapshot(store._db,session_id)
        if len(snapshot)!=1:raise _error()
        parent=snapshot[0];events,_=_decoded(parent)
        row=parent['session']
        claim=_one(events,'managed.office_claim');seal=_one(events,'managed.office_resume_binding')
        runtime=_resume_runtime()
        scope={'scope':'managed_content_copy_only','namespace_id':contract.layout.namespace_id,'registry_sha256':contract.layout.registry_sha256,'project':str(contract.layout.project)}
        if (_one(events,'managed.scope')!=scope or _one(events,'managed.office_runtime')!={'schema_version':1,'runtime':runtime}
            or seal.get('runtime')!=runtime or seal.get('binding')!=contract.binding
            or row['root']!=str(contract.layout.project) or row['parent_id'] is not None
            or row['agent']!='[unicore] Office '+contract.nonce or json.loads(row['profile'])!=asdict(contract.profile)):
            raise _error()
        checkers=[e['payload'] for e in events if e['kind']=='verification.spec_binding']
        if checkers!=([seal['verification_identity']] if seal.get('verification_identity') is not None else []):raise _error()
        policies=[e['payload'] for e in events if e['kind']=='execution.policy']
        if not policies or any(p.get('source')!=seal.get('source_identity') for p in policies):raise _error()
        if (row['status']!='pending' or parent['messages'] or parent['actions'] or
            any(a['state']!='closed' for a in parent['attempts']) or claim!=contract.binding):raise _error()
        choices=[json.loads(e['payload']) for e in parent['events'] if e['kind']=='autonomy.selected']
        if choices and choices[-1].get('mode')!='ask':
            raise OldOfficeContextError('Select Ask explicitly before importing historical Office context')
        assert_lease(store,lease)
        return snapshot

@dataclass(frozen=True)
class OldOfficeContextPreview:
    preview:ImportPreview
    _target:bytes
    source_snapshot_sha256:str
    saved_state:str
    _source_binding:object=None
    def target_identity(self):return json.loads(self._target)
    def validate_target(self,contract,store,session_id,*,lease=None):
        try:
            if lease is None:
                with store.lease(session_id) as owned:
                    return self.validate_target(contract,store,session_id,lease=owned)
            if _json(_identity(contract,store,session_id,self._source_binding))!=self._target:raise _error()
            before=_target_empty(contract,store,session_id,lease)
            # A readiness callback must not change target state between proof and
            # dispatch. No source data is ever reread at confirmation/consumption.
            contract.validate()
            from .sessions import office_resume_snapshot
            from .attempts import assert_lease
            with store._lock:
                assert_lease(store,lease)
                if office_resume_snapshot(store._db,session_id)!=before:raise _error()
                from .managed_office import _decoded,_one
                seal=_one(_decoded(before[0])[0],'managed.office_resume_binding')
                expected=self.target_identity()
                if (_sha(_json(seal.get('source_identity')))!=expected['source_identity_sha256'] or
                    _sha(_json(seal.get('verification_identity')))!=expected['checker_identity_sha256']):raise _error()
            return self
        except OldOfficeContextError:raise
        except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError):raise _error() from None
    def guard(self,contract):
        preview=self
        @contextmanager
        def owned_guard(store,session_id,lease):
            preview.validate_target(contract,store,session_id,lease=lease)
            yield  # Do not catch/relabel errors from the actual Agent run.
        return owned_guard


def _overlap(source,target):
    source.validate();target.validate()
    a,b=source.namespace,target.namespace
    if a==b or a in b.parents or b in a.parents:raise OldOfficeContextError('Historical context requires distinct, non-overlapping source and target namespaces')
    if (a.stat().st_dev,a.stat().st_ino)==(b.stat().st_dev,b.stat().st_ino):raise _error()

def _capture(layout):
    layout.validate()
    path=layout.state/'sessions.sqlite3'
    flags=os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC
    directory=os.open('/',flags|platform_compat.O_DIRECTORY)
    fd=None
    try:
        for name in path.parts[1:-1]:
            child=os.open(name,flags|platform_compat.O_DIRECTORY,dir_fd=directory)
            os.close(directory);directory=child
        def no_sidecars():
            for suffix in ('-wal','-shm','-journal'):
                try:os.stat(path.name+suffix,dir_fd=directory,follow_symlinks=False)
                except FileNotFoundError:continue
                raise OldOfficeContextError('Live WAL/journal history is unsupported; no checkpoint or repair was attempted')
        no_sidecars()
        fd=os.open(path.name,flags|platform_compat.O_NONBLOCK,dir_fd=directory)
        before=os.fstat(fd)
        def identity(s):return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,s.st_uid,s.st_nlink)
        if not stat.S_ISREG(before.st_mode) or before.st_uid!=platform_compat.getuid() or before.st_nlink!=1 or before.st_mode&0o077 or not 100<=before.st_size<=MAX_DATABASE_BYTES:raise _error()
        data=bytearray()
        while len(data)<=MAX_DATABASE_BYTES:
            chunk=os.read(fd,min(65536,MAX_DATABASE_BYTES+1-len(data)))
            if not chunk:break
            data.extend(chunk)
        after=os.fstat(fd);current=os.stat(path.name,dir_fd=directory,follow_symlinks=False)
        no_sidecars();layout.validate()
        if identity(before)!=identity(after) or identity(after)!=identity(current) or len(data)!=before.st_size:raise OldOfficeContextError('Historical database changed during preview; retry with a stable source')
        if bytes(data[:16])!=b'SQLite format 3\0' or bytes(data[18:20])!=b'\x01\x01':raise OldOfficeContextError('Only standalone rollback-mode historical databases are supported')
        return bytes(data)
    finally:
        if fd is not None:os.close(fd)
        os.close(directory)


def _schema_reference():
    """Reviewed local DDL only. Never execute SQL from captured metadata."""
    from .attempts import SCHEMA
    db=sqlite3.connect(':memory:')
    try:
        for sql in (
            'CREATE TABLE sessions (id TEXT PRIMARY KEY, root TEXT NOT NULL, profile TEXT NOT NULL, agent TEXT NOT NULL, parent_id TEXT REFERENCES sessions(id), status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)',
            'CREATE TABLE messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id), body TEXT NOT NULL)',
            'CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id), kind TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)'):
            db.execute(sql)
        for name in ('sessions','messages','events'):
            db.execute('ALTER TABLE '+name+' RENAME TO v2_'+name)
            db.execute('CREATE VIEW '+name+' AS SELECT * FROM v2_'+name)
        for sql in SCHEMA:db.execute(sql)
        for name in ('messages','events'):db.execute('CREATE INDEX v2_'+name+'_session ON v2_'+name+'(session_id,seq)')
        return _schema(db)
    finally:db.close()

def _schema(db):
    rows=db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema LIMIT 65').fetchall()
    if len(rows)>64:raise OldOfficeContextError('Historical database schema exceeds bounds')
    return sorted((kind,name,table,' '.join(sql.split()) if sql is not None else None)
        for kind,name,table,sql in rows)

def _open_snapshot(data):
    if not hasattr(sqlite3.Connection,'deserialize') or not hasattr(sqlite3.Connection,'setconfig'):raise OldOfficeContextError('Defensive in-memory SQLite import is unavailable')
    db=sqlite3.connect(':memory:')
    try:
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE,True)
        db.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA,False)
        db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION,False)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_ROW_BYTES*2)
        db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,16384)
        db.deserialize(data)
        db.execute('PRAGMA trusted_schema=OFF');db.execute('PRAGMA query_only=ON');db.execute('PRAGMA temp_store=MEMORY')
        deadline=time.monotonic()+2
        db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
        if db.execute('PRAGMA user_version').fetchone()[0]!=2 or _schema(db)!=_schema_reference():raise OldOfficeContextError('Historical database schema is unsupported')
        # Only the exact reviewed ordinary schema reaches content validation.
        if db.execute('PRAGMA quick_check(1)').fetchall()!=[('ok',)]:raise OldOfficeContextError('Historical database is structurally invalid')
        allowed={'sqlite_master':{'type','name','tbl_name','sql'},'sqlite_schema':{'type','name','tbl_name','sql'},
                 'v2_format':{'version'},'v2_sessions':{'id','root','parent_id','status'},
                 'v2_messages':{'seq','session_id','body'},'v2_events':{'session_id','kind','payload'}}
        def authorize(action,arg1,arg2,database,trigger):
            if trigger is not None:return sqlite3.SQLITE_DENY
            if action==sqlite3.SQLITE_SELECT:return sqlite3.SQLITE_OK
            if action==sqlite3.SQLITE_READ and arg1 in allowed and ((database=='main' and arg2 in allowed[arg1]) or (database in ('main',None) and arg2=='')):return sqlite3.SQLITE_OK
            if action==sqlite3.SQLITE_FUNCTION and (arg2 or '').lower() in ('length','sum','coalesce'):return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        db.set_authorizer(authorize)
        if db.execute('SELECT version FROM v2_format').fetchall()!=[(2,)]:raise _error()
        return db
    except BaseException:
        db.close();raise


def _project(data,layout,sid):
    db=_open_snapshot(data)
    try:
        session=db.execute('SELECT root,parent_id,status FROM v2_sessions WHERE id=?',(sid,)).fetchall()
        if len(session)!=1 or session[0][0]!=str(layout.project) or session[0][1] is not None:raise _error()
        # Historical receipts identify a source, never grant new runtime authority.
        metadata=db.execute("SELECT kind,payload FROM v2_events WHERE session_id=? AND kind IN ('managed.scope','managed.office_claim') LIMIT 3",(sid,)).fetchall()
        if len(metadata)!=2 or len({kind for kind,_ in metadata})!=2:raise _error()
        for kind,raw in metadata:
            if not isinstance(raw,str) or len(raw.encode())>16384:raise _error()
            value=json.loads(raw)
            if not isinstance(value,dict) or value.get('project')!=str(layout.project):raise _error()
            if kind=='managed.scope' and (value.get('namespace_id'),value.get('registry_sha256'))!=(layout.namespace_id,layout.registry_sha256):raise _error()
        lengths=db.execute('SELECT length(CAST(body AS BLOB)) FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT 2001',(sid,)).fetchall()
        if not lengths or len(lengths)>MAX_MESSAGES or any(n is None or n>MAX_ROW_BYTES for (n,) in lengths) or sum(n for (n,) in lengths)>MAX_MESSAGE_BYTES:raise OldOfficeContextError('Historical conversation exceeds bounded preview limits')
        messages=[];omitted=0
        for (raw,) in db.execute('SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT 2001',(sid,)):
            value=json.loads(raw)
            if not isinstance(value,dict):raise _error()
            if value.get('role') in ('user','assistant') and isinstance(value.get('content'),str):
                messages.append((value['role'],value['content']))
            else:omitted+=1
        state='saved_completed_not_verified' if session[0][2]=='completed' else 'saved_incomplete_or_unknown'
        return messages,omitted,state
    finally:db.close()


def preview_old_office_context(source_namespace,session_id,*,target_contract,target_store,target_source_binding=None,start=0,stop=None):
    try:
        if not isinstance(session_id,str) or not re.fullmatch('[0-9a-f]{32}',session_id):raise _error()
        source=open_managed_layout(source_namespace)
        _overlap(source,target_contract.layout)
        target_sid=target_contract.session_id
        identity=_json(_identity(target_contract,target_store,target_sid,target_source_binding))
        # Validate the recipient/empty target before reading historical content.
        placeholder=OldOfficeContextPreview(ImportPreview('old-office','',(),'',0,0),identity,'','',target_source_binding)
        placeholder.validate_target(target_contract,target_store,target_sid)
        data=_capture(source)
        messages,omitted,state=_project(data,source,session_id)
        warnings=['Only archived user/assistant text is included; system messages, tool records, attachments, profiles and permissions are omitted.',
                  'Historical action outcomes remain unresolved. This context does not resume or replay any task.',
                  'The new Office recipient uses current bindings and Ask; no historical authority is inherited.']
        if omitted:warnings.append('{} non-conversation records omitted'.format(omitted))
        if state!='saved_completed_not_verified':warnings.append('Source history was not saved as completed; partial context is not evidence of completed effects.')
        preview=preview_records(messages,source='old-office',warnings=warnings,start=start,stop=stop)
        result=OldOfficeContextPreview(preview,identity,_sha(data),state,target_source_binding)
        result.validate_target(target_contract,target_store,target_sid)
        return result
    except OldOfficeContextError:raise
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,AttributeError,RuntimeError,RecursionError):raise _error() from None
