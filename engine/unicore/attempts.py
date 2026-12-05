"""Authoritative attempt/action journal. No automatic execution or retry."""
import copy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from .sessions import SessionStoreError, _json, _now, _root


class RecoveryRequired(SessionStoreError):
    def __init__(self, message, *, prompt_not_persisted=False):
        super().__init__(message)
        self.prompt_not_persisted = prompt_not_persisted


SCHEMA = (
    'CREATE TABLE v2_format (version INTEGER PRIMARY KEY CHECK(version=2))',
    'INSERT INTO v2_format VALUES (2)',
    '''CREATE TABLE v2_attempts (session_id TEXT NOT NULL REFERENCES v2_sessions(id),
       generation INTEGER NOT NULL, nonce TEXT NOT NULL, binding TEXT NOT NULL,
       state TEXT NOT NULL, PRIMARY KEY(session_id,generation))''',
    '''CREATE TABLE v2_actions (seq INTEGER PRIMARY KEY AUTOINCREMENT,
       action_id TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL REFERENCES v2_sessions(id),
       generation INTEGER NOT NULL, kind TEXT NOT NULL, call_id TEXT, batch_id TEXT,
       ordinal INTEGER NOT NULL, tool_name TEXT, arguments TEXT NOT NULL,
       request_hash TEXT NOT NULL, schema_hash TEXT NOT NULL, runtime_hash TEXT NOT NULL,
       binding TEXT NOT NULL, state TEXT NOT NULL, result TEXT, message_seq INTEGER,
       revision INTEGER NOT NULL DEFAULT 0)''',
    'CREATE INDEX v2_actions_session ON v2_actions(session_id,seq)',
    'CREATE UNIQUE INDEX v2_actions_call ON v2_actions(session_id,call_id) WHERE call_id IS NOT NULL',
)


def validate_schema(db):
    if db.execute('PRAGMA user_version').fetchone()[0] != 2:
        raise SessionStoreError('Unsupported session database version')
    expected = {'sessions': 'view', 'messages': 'view', 'events': 'view',
                'v2_sessions': 'table', 'v2_messages': 'table', 'v2_events': 'table',
                'v2_attempts': 'table', 'v2_actions': 'table', 'v2_format':'table'}
    found = dict(db.execute("SELECT name,type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
    if (any(found.get(name) != kind for name, kind in expected.items()) or
            [r[0] for r in db.execute('SELECT version FROM v2_format')] != [2]):
        raise SessionStoreError('Invalid fenced session schema')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class LeaseHandle:
    session_id: str
    nonce: str
    descriptor: int


@dataclass(frozen=True)
class Owner:
    lease: LeaseHandle
    generation: int
    nonce: str
    binding: str

    @property
    def session_id(self):
        return self.lease.session_id


def session_binding(store, session_id):
    row = store._db.execute('SELECT root,profile FROM v2_sessions WHERE id=?', (session_id,)).fetchone()
    if row is None:
        raise SessionStoreError('Attempt session unavailable')
    root = _root(row['root'])
    info = Path(root).stat()
    return digest({'root': root, 'root_identity': [info.st_dev, info.st_ino],
                   'profile': json.loads(row['profile'])})


def assert_lease(store, lease):
    if store._lease_handles.get(getattr(lease, 'nonce', None)) is not lease:
        raise SessionStoreError('Attempt lease unavailable')
    info = os.fstat(lease.descriptor)
    path = store.path.parent / (store.path.name + '.leases') / (lease.session_id + '.lock')
    current = path.lstat()
    if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
        raise SessionStoreError('Attempt lease changed')


def assert_owner(store, owner):
    if not isinstance(owner, Owner):
        raise SessionStoreError('Attempt owner required')
    assert_lease(store, owner.lease)
    current = store._db.execute('SELECT generation,nonce,binding,state FROM v2_attempts WHERE session_id=? ORDER BY generation DESC LIMIT 1', (owner.session_id,)).fetchone()
    if (current is None or current['generation'] != owner.generation or current['nonce'] != owner.nonce
            or current['binding'] != owner.binding or current['state'] != 'active'
            or session_binding(store, owner.session_id) != owner.binding):
        raise SessionStoreError('Attempt ownership changed')


class ActionJournal:
    def __init__(self, store, session_id):
        self.store = store
        self.session_id = session_id

    def _assert_owner(self, owner):
        assert_owner(self.store, owner)
        if owner.session_id != self.session_id:
            raise SessionStoreError('Attempt session mismatch')

    def claim(self, lease):
        s = self.store
        with s._lock, s._db:
            if lease.session_id != self.session_id:
                raise SessionStoreError('Attempt lease mismatch')
            assert_lease(s, lease)
            if lease.nonce in s._attempt_owners:
                raise SessionStoreError('A live lease already owns an attempt')
            binding = session_binding(s, self.session_id)
            generation = s._db.execute('SELECT coalesce(max(generation),0)+1 FROM v2_attempts WHERE session_id=?', (self.session_id,)).fetchone()[0]
            owner = Owner(lease, generation, uuid.uuid4().hex, binding)
            s._db.execute("UPDATE v2_attempts SET state='superseded' WHERE session_id=? AND state='active'", (self.session_id,))
            s._db.execute('INSERT INTO v2_attempts VALUES (?,?,?,?,?)', (self.session_id, generation, owner.nonce, binding, 'active'))
            s._attempt_owners[lease.nonce] = owner
            return owner

    def close(self, owner):
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            s._db.execute("UPDATE v2_attempts SET state='closed' WHERE session_id=? AND generation=?", (self.session_id, owner.generation))
            s._attempt_owners.pop(owner.lease.nonce, None)

    def require_resolved(self):
        with self.store._lock:
            if self.store._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND state IN ('prepared','started') LIMIT 1", (self.session_id,)).fetchone():
                raise RecoveryRequired('Explicit action recovery is required; no request was executed')

    def _get(self, action_id):
        if not isinstance(action_id, str) or not re.fullmatch('[0-9a-f]{32}', action_id):
            raise SessionStoreError('Invalid action selection')
        row = self.store._db.execute('SELECT * FROM v2_actions WHERE session_id=? AND action_id=?', (self.session_id, action_id)).fetchone()
        if row is None:
            raise SessionStoreError('Action unavailable')
        return dict(row)

    @staticmethod
    def fingerprint(row):
        return digest({key:row[key] for key in ('action_id','session_id','generation','kind','call_id',
            'batch_id','ordinal','tool_name','request_hash','schema_hash','runtime_hash','binding','state','revision')})

    def selected(self, action_id, fingerprint):
        with self.store._lock:
            row = self._get(action_id)
            if self.fingerprint(row) != fingerprint:
                raise SessionStoreError('Action selection changed')
            if row['binding'] != session_binding(self.store, self.session_id):
                raise SessionStoreError('Action session binding changed')
            return row

    def view(self):
        with self.store._lock:
            rows = self.store._db.execute("SELECT action_id,session_id,generation,kind,call_id,batch_id,ordinal,tool_name,request_hash,schema_hash,runtime_hash,binding,state,revision FROM v2_actions WHERE session_id=? ORDER BY state IN ('prepared','started') DESC,seq ASC LIMIT 33", (self.session_id,)).fetchall()
            return {'schema_version': 1, 'scope': 'current_session', 'session_id':self.session_id,
                    'blocked':bool(self.store._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND state IN ('prepared','started') LIMIT 1",(self.session_id,)).fetchone()),
                    'actions': [{'action_id': r['action_id'], 'kind': r['kind'], 'tool_name': r['tool_name'],
                                 'state': r['state'], 'fingerprint': self.fingerprint(dict(r)),
                                 'can_discard': r['state'] == 'prepared',
                                 'can_acknowledge': r['state'] == 'started',
                                 'can_continue': False,
                                 **({'reason': self._provider_reason(r['action_id'])} if r['kind'] == 'provider' else {})}
                                for r in rows[:32]],
                    'truncated': len(rows) > 32}

    def _provider_reason(self, action_id):
        """Last recorded client-side observation for a provider action, or ''. Caller holds the lock."""
        row = self.store._db.execute(
            "SELECT payload FROM v2_events WHERE session_id=? AND kind='provider_failed' "
            "AND json_extract(payload,'$.action_id')=? ORDER BY seq DESC LIMIT 1", (self.session_id, action_id)).fetchone()
        if row is None:
            return ''
        try:
            reason = json.loads(row['payload']).get('reason')
        except (ValueError, TypeError, AttributeError):
            return ''
        return reason[:240] if isinstance(reason, str) else ''

    def _insert(self, owner, *, kind, arguments, request_hash, schema_hash='', runtime_hash='', call_id=None,
                batch_id=None, ordinal=0, tool_name=None):
        action_id = uuid.uuid4().hex
        self.store._db.execute('''INSERT INTO v2_actions
            (action_id,session_id,generation,kind,call_id,batch_id,ordinal,tool_name,arguments,
             request_hash,schema_hash,runtime_hash,binding,state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (action_id,self.session_id,owner.generation,kind,call_id,batch_id,ordinal,tool_name,
             _json(arguments),request_hash,schema_hash,runtime_hash,owner.binding,'prepared'))
        return action_id

    def import_legacy_provider(self, owner):
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            if s._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND kind='provider' LIMIT 1", (self.session_id,)).fetchone():
                return
            row = s._db.execute("SELECT seq,kind FROM v2_events WHERE session_id=? AND kind IN ('provider_start','assistant','completed') ORDER BY seq DESC LIMIT 1", (self.session_id,)).fetchone()
            if row is not None and row['kind'] == 'provider_start':
                # No reliable legacy request body: this is NOT an exact request-deduplication key.
                action = self._insert(owner,kind='provider',arguments={},
                    request_hash=digest({'legacy_unbound_provider_event':row['seq']}))
                s._db.execute("UPDATE v2_actions SET state='started' WHERE action_id=?", (action,))

    def import_legacy_unknown(self, owner, call):
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            if s._db.execute('SELECT 1 FROM v2_actions WHERE session_id=? AND call_id=?', (self.session_id,call['id'])).fetchone():
                return
            try:
                args = json.loads(call['function']['arguments'])
                request_hash = digest({'name':call['function']['name'],'args':args})
            except (ValueError, TypeError, KeyError, RecursionError):
                args = {}
                request_hash = ''
            action = self._insert(owner, kind='tool', arguments=args, request_hash=request_hash,
                                  call_id=call['id'], tool_name=call['function']['name'], batch_id='legacy')
            s._db.execute("UPDATE v2_actions SET state='started' WHERE action_id=?", (action,))

    def provider_prepare(self, owner, request_hash):
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            return self._insert(owner, kind='provider', arguments={}, request_hash=request_hash)

    def _prior_complete(self, row):
        if row['kind'] == 'tool' and self.store._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND batch_id=? AND ordinal<? AND state!='completed' LIMIT 1", (self.session_id,row['batch_id'],row['ordinal'])).fetchone():
            raise RecoveryRequired('Earlier batch action is not completed')
        if row['kind'] == 'tool' and self.store._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND batch_id=? AND state IN ('started','unknown_acknowledged') LIMIT 1", (self.session_id,row['batch_id'])).fetchone():
            raise RecoveryRequired('Batch contains an unknown action outcome')

    def start(self, owner, action_id, expected_fingerprint=None, event=None):
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            row = self._get(action_id)
            if row['binding'] != owner.binding or row['state'] != 'prepared':
                raise RecoveryRequired('Only an unchanged prepared action may start')
            if expected_fingerprint is not None and self.fingerprint(row) != expected_fingerprint:
                raise RecoveryRequired('Action selection changed')
            self._prior_complete(row)
            if s._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND (request_hash=? OR request_hash='') AND kind=? AND state IN ('started','unknown_acknowledged') LIMIT 1", (self.session_id,row['request_hash'],row['kind'])).fetchone():
                raise RecoveryRequired('An identical action has an unknown outcome; retry is blocked')
            s._db.execute("UPDATE v2_actions SET state='started',generation=?,revision=revision+1 WHERE action_id=?", (owner.generation, action_id))
            if event:
                s._insert_record(self.session_id, kind=event[0], payload=event[1])

    def provider_complete(self, owner, action_id, message, payload, specs):
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            row = self._get(action_id)
            if row['kind'] != 'provider' or row['state'] != 'started' or row['generation'] != owner.generation:
                raise SessionStoreError('Provider action is not owned and started')
            s._insert_record(self.session_id, kind='assistant', payload=payload, message=message)
            seq = s._db.execute('SELECT max(seq) FROM v2_messages WHERE session_id=?', (self.session_id,)).fetchone()[0]
            s._db.execute("UPDATE v2_actions SET state='completed',message_seq=?,revision=revision+1 WHERE action_id=?", (seq,action_id))
            return [self._insert(owner, kind='tool', batch_id=action_id, ordinal=i, **spec) for i,spec in enumerate(specs)]

    def provider_failure_note(self, owner, action_id, reason):
        """Keep the unknown state, but record what the client observed so /recover can explain it."""
        if not isinstance(reason, str):
            return
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            row = self._get(action_id)
            if row['kind'] != 'provider' or row['state'] != 'started':
                return
            s._insert_record(self.session_id, kind='provider_failed', payload={'action_id': action_id, 'reason': reason[:240]})

    def acknowledge_provider_failure(self, owner, action_id):
        """A failed model request closes itself as 'unknown, acknowledged': it ran no tools and changed nothing
        outside the session, so the person can simply send again instead of walking through /recover."""
        with self.store._lock:
            row = self._get(action_id)
            if row['kind'] != 'provider' or row['state'] != 'started':
                return None
            fingerprint = self.fingerprint(row)
        return self.resolve(owner, action_id, fingerprint, 'acknowledge_unknown')

    def close_stale_provider_requests(self, owner):
        """Model requests an earlier run left open (a crash, a closed window, Ctrl-C) close themselves: a model
        request runs no tools and changes nothing outside the session, so the next message must not be blocked by a
        «decide about this record» dialog (24.11, Windows). Tool actions keep the explicit /recover. Returns how many."""
        with self.store._lock:
            rows = [dict(row) for row in self.store._db.execute(
                "SELECT * FROM v2_actions WHERE session_id=? AND kind='provider' AND state IN ('prepared','started') "
                "AND generation<? ORDER BY seq", (self.session_id, owner.generation)).fetchall()]
        closed = 0
        for row in rows:
            resolution = 'acknowledge_unknown' if row['state'] == 'started' else 'discard_prepared'
            try:
                self.resolve(owner, row['action_id'], self.fingerprint(row), resolution)
                closed += 1
            except (RecoveryRequired, SessionStoreError, ValueError):
                pass
        return closed

    def complete(self, owner, action_id, result):
        if not isinstance(result, str) or len(result) > 4*1024*1024:
            raise SessionStoreError('Invalid action result; outcome unknown')
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            row = self._get(action_id)
            if row['kind'] != 'tool' or row['state'] != 'started' or row['generation'] != owner.generation:
                raise SessionStoreError('Tool action is not owned and started')
            message = {'role':'tool','tool_call_id':row['call_id'],'content':result}
            s._insert_record(self.session_id, kind='tool_result', payload={'id':row['call_id'],'name':row['tool_name'],'result':result}, message=message)
            seq = s._db.execute('SELECT max(seq) FROM v2_messages WHERE session_id=?', (self.session_id,)).fetchone()[0]
            s._db.execute("UPDATE v2_actions SET state='completed',result=?,message_seq=?,revision=revision+1 WHERE action_id=?", (result,seq,action_id))
            return message

    def resolve(self, owner, action_id, fingerprint, resolution):
        s = self.store
        with s._lock, s._db:
            self._assert_owner(owner)
            row = self.selected(action_id, fingerprint)
            expected = {'discard_prepared':'prepared','acknowledge_unknown':'started'}.get(resolution)
            if expected is None or row['state'] != expected:
                raise RecoveryRequired('Action cannot be resolved this way')
            state = 'closed_without_execution' if expected == 'prepared' else 'unknown_acknowledged'
            code = 'not_executed' if expected == 'prepared' else 'uncertain'
            result = _json({'ok':False,'error':{'code':code,'message':'Action was not executed by recovery.' if expected == 'prepared' else 'Previous outcome remains unknown. No action was replayed.'}})
            # Preserve assistant/tool message ordering when closing a batch.
            if row['kind'] == 'tool' and s._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND batch_id=? AND ordinal<? AND state IN ('prepared','started') LIMIT 1", (self.session_id,row['batch_id'],row['ordinal'])).fetchone():
                raise RecoveryRequired('Resolve earlier batch actions first')
            message = {'role':'tool','tool_call_id':row['call_id'],'content':result} if row['kind']=='tool' else None
            kind = ('tool_uncertain' if expected == 'started' else 'tool_not_executed') if row['kind']=='tool' else 'action_resolved'
            s._insert_record(self.session_id,kind=kind,payload={'action_id':action_id,'state':state,'id':row['call_id'],'name':row['tool_name']},message=message)
            s._db.execute('UPDATE v2_actions SET state=?,result=?,revision=revision+1 WHERE action_id=?',(state,result,action_id))
            return {'schema_version':1,'action_id':action_id,'state':state,'executed':False}


BUILTINS = ('read_file','read_file_chunk','list_files','search_files','edit_file','write_file','run_command','multi_edit')
from .tools import ToolExecutor as _PinnedToolExecutor
from .mode_tools import ModeTools as _PinnedModeTools
from . import mode_tools as _mode_module
_PINNED_EXECUTE = _PinnedToolExecutor.execute
_PINNED_INIT = _PinnedToolExecutor.__init__
_PINNED_SCHEMAS = _PinnedToolExecutor.schemas
_PINNED_HANDLERS = {name:getattr(_PinnedToolExecutor,'_'+name) for name in BUILTINS}



from . import tools as _tools_module
import types as _types
_PINNED_CLASS_MAPS = {cls:dict(vars(cls)) for cls in (_PinnedToolExecutor, _tools_module.ToolError, _PinnedModeTools)}
_PINNED_MODULE_FUNCTIONS = {name:(value,value.__code__) for name,value in vars(_tools_module).items()
                            if isinstance(value,_types.FunctionType)}
_PINNED_CLASS_CODES = {}
for _cls, _members in _PINNED_CLASS_MAPS.items():
    for _name, _member in _members.items():
        _func = _member.__func__ if isinstance(_member,(staticmethod,classmethod)) else _member
        if isinstance(_func,_types.FunctionType):
            _PINNED_CLASS_CODES[(_cls,_name)] = (_func,_func.__code__)
_PINNED_CONSTANTS = {name:copy.deepcopy(value) for name,value in vars(_tools_module).items() if name.isupper()}
_PINNED_GLOBALS = {name:value for name,value in vars(_tools_module).items() if not name.startswith('__')}
_PINNED_MODE_GLOBALS = {name:value for name,value in vars(_mode_module).items() if not name.startswith('__')}
_PINNED_FUNCTION_STATE = {}
def _pin_function(function):
    if not isinstance(function,_types.FunctionType) or function in _PINNED_FUNCTION_STATE:
        return
    closure = tuple(cell.cell_contents for cell in (function.__closure__ or ()))
    _PINNED_FUNCTION_STATE[function] = (function.__code__, function.__defaults__,
        copy.deepcopy(function.__kwdefaults__), closure)
    for value in closure:
        _pin_function(value)
    _pin_function(getattr(function,'__wrapped__',None))
for _function,_code in list(_PINNED_MODULE_FUNCTIONS.values()) + list(_PINNED_CLASS_CODES.values()):
    _pin_function(_function)



def runtime_intact(tools, gate=None):
    # Detect supported Python extension/monkeypatch changes. Not a sandbox against
    # arbitrary interpreter/stdlib mutation by trusted in-process Python callers.
    mode_globals = {name:value for name,value in vars(_mode_module).items() if not name.startswith('__')}
    if set(mode_globals) != set(_PINNED_MODE_GLOBALS) or any(mode_globals[name] is not value for name,value in _PINNED_MODE_GLOBALS.items()):
        return False
    if gate is not None and any(name in vars(gate) for name in _PINNED_CLASS_MAPS[_PinnedModeTools]):
        return False
    current_globals = {name:value for name,value in vars(_tools_module).items() if not name.startswith('__')}
    if set(current_globals) != set(_PINNED_GLOBALS) or any(current_globals[name] is not value for name,value in _PINNED_GLOBALS.items()):
        return False
    for function,(code,defaults,kwdefaults,closure) in _PINNED_FUNCTION_STATE.items():
        current_closure = tuple(cell.cell_contents for cell in (function.__closure__ or ()))
        if (function.__code__ is not code or function.__defaults__ is not defaults or
                function.__kwdefaults__ != kwdefaults or len(current_closure) != len(closure)
                or any(a is not b for a,b in zip(current_closure,closure))):
            return False
    for cls,members in _PINNED_CLASS_MAPS.items():
        current = vars(cls)
        if set(current) != set(members) or any(current[name] is not value for name,value in members.items()):
            return False
    for name,(function,code) in _PINNED_MODULE_FUNCTIONS.items():
        if getattr(_tools_module,name,None) is not function or function.__code__ is not code:
            return False
    for function,code in _PINNED_CLASS_CODES.values():
        if function.__code__ is not code:
            return False
    if any(getattr(_tools_module,name,None) != value for name,value in _PINNED_CONSTANTS.items()):
        return False
    if any(name in vars(tools) for name in _PINNED_CLASS_MAPS[_PinnedToolExecutor]):
        return False
    return True


def _runtime_files_digest():
    base = Path(__file__).parent
    return digest({name: hashlib.sha256((base/name).read_bytes()).hexdigest()
                   for name in ('attempts.py','engine.py','goals.py','goal_run.py','session_catalog.py','session_labels.py','tools.py','sessions.py','mode_tools.py','managed_workspace.py','guarded_preflight.py','darwin_acl.py','working_snapshot.py','darwin_metadata.py','darwin_publish.py')})


_LOADED_RUNTIME_DIGEST = _runtime_files_digest()


def runtime_digest():
    # Never stamp newly changed disk contents as identity of already loaded code.
    # Drift disables continuation; this is not a signature or interpreter sandbox.
    return _LOADED_RUNTIME_DIGEST if _runtime_files_digest() == _LOADED_RUNTIME_DIGEST else ''


def continuation_executor(tools):
    gate = tools if type(tools) is _PinnedModeTools else None
    core = gate.executor if gate is not None else tools
    if type(core) is not _PinnedToolExecutor or not runtime_intact(core,gate):
        return None
    if gate is not None and (gate.mode not in ('single','multi') or type(gate.available) is not bool):
        return None
    return core


def require_safe_approval(args):
    from .context_import import _SECRET_PATTERNS
    import unicodedata
    preview = json.dumps(args,ensure_ascii=True,allow_nan=False)
    if len(preview) > 16384:
        raise RecoveryRequired('Action is unavailable for complete local approval')
    text = json.dumps(args,ensure_ascii=False,allow_nan=False)
    values = []
    def visit(value):
        if isinstance(value,str):values.append(value)
        elif isinstance(value,dict):
            for key,item in value.items():visit(key);visit(item)
        elif isinstance(value,list):
            for item in value:visit(item)
    visit(args)
    if (any(re.search(pattern,text) for pattern in _SECRET_PATTERNS) or
            any(any((unicodedata.category(c) in ('Cc','Cf') and c not in '\n\t') for c in value) for value in values)):
        raise RecoveryRequired('Action is unavailable for complete local approval')
    paths = [args[key] for key in ('path','cwd') if isinstance(args.get(key),str)]
    paths += [value for value in args.get('argv',[]) if isinstance(value,str)]
    if any(re.search(r'(?i)(?:secret|credential|password|token|private[_-]?key|id_rsa|id_ed25519|(?:^|[/\\])\.(?:env(?:[./_-]|$)|ssh(?:/|$)|aws(?:/|$)|gnupg(?:/|$)|netrc$|npmrc$))',path) for path in paths):
        raise RecoveryRequired('Action is unavailable for complete local approval')


def tool_spec(tools, name, args, schema, binding, custom_executor=False):
    from .tools import ToolExecutor
    runtime = ''
    original = tools
    tools = continuation_executor(tools)
    if (type(tools) is _PinnedToolExecutor and not custom_executor and name in BUILTINS
            and runtime_intact(tools)
            and ToolExecutor.__init__ is _PINNED_INIT and ToolExecutor.schemas is _PINNED_SCHEMAS
            and ToolExecutor.execute is _PINNED_EXECUTE
            and getattr(ToolExecutor,'_'+name,None) is _PINNED_HANDLERS[name]):
        handler = tools._tools.get(name, (None,None))[1]
        if (getattr(handler,'__self__',None) is tools and
                getattr(handler,'__func__',None) is _PINNED_HANDLERS[name]
                and getattr(tools.execute,'__func__',None) is _PINNED_EXECUTE):
            expected = tools._tools[name][0]
            if schema == expected and (type(original) is not _PinnedModeTools or name not in original.MULTI_TOOLS):
                runtime = runtime_digest()
    schema_hash = digest(schema)
    return {'tool_name':name,'arguments':copy.deepcopy(args),'schema_hash':schema_hash,
            'runtime_hash':runtime,
            'request_hash':digest({'name':name,'args':args})}
