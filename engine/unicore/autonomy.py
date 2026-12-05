"""Caller-issued exact-file auto-edit grants, not unrestricted process authority.

YOLO+ adds a local-search-first instruction; it grants no additional capability.
No durable event can reconstruct a grant. Unsupported metadata falls back to ask.
"""
from . import platform_compat
from dataclasses import dataclass
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading
import types
import uuid
import weakref
from . import working_snapshot as _snapshot
from . import managed_workspace as _managed
from . import darwin_acl as _darwin_acl


class AutonomyError(ValueError):
    pass


_SUFFIXES=frozenset(('.py','.js','.ts','.tsx','.jsx','.md','.txt','.css','.html',
                    '.rs','.go','.java','.c','.h','.cpp','.hpp','.rb','.kt','.swift'))
_RESERVED=frozenset(('agents.md','skill.md','credentials','secrets','auth','keys',
                     'deploy','deployment','infra','infrastructure','scripts','hooks',
                     'config','configuration','settings','runtime','state','cache','artifacts','sessions',
                     'venv','node_modules','__pycache__',
                     'sitecustomize.py','usercustomize.py','setup.py','conftest.py'))
PLUS_INSTRUCTION=('For this task, inspect the available local project context before optional questions. '
                  'Choose reversible implementation details yourself within the user-approved task. '
                  'Ask when consequential intent, required permission or necessary information remains missing. '
                  'This strategy does not grant web access, commands, resources or other permissions.')


def _json(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False)


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _path_allowed(name):
    from .working_snapshot import safe_path
    safe_path(name)
    parts=Path(name).parts
    if (any(c in name for c in '*?[]') or any(p.startswith('.') or p.lower() in _RESERVED for p in parts)
            or Path(name).stem.lower() in _RESERVED or Path(name).suffix.lower() not in _SUFFIXES):
        raise AutonomyError('Path is outside the ordinary-source auto-edit scope')


def _root_identity(root):
    root=Path(root)
    if root.absolute()!=root.resolve(strict=True):raise AutonomyError('Auto-edit root is redirected')
    value=root.stat()
    if not stat.S_ISDIR(value.st_mode):raise AutonomyError('Auto-edit root is not a directory')
    return (value.st_dev,value.st_ino)


@dataclass(frozen=True)
class AutonomyGrant:
    mode:str
    session_id:str
    root:str
    root_identity:tuple
    paths:tuple
    nonce:str

    def public_view(self):
        return {'schema_version':1,'mode':self.mode,'scope':'exact_caller_selected_files',
                'paths':list(self.paths),'path_count':len(self.paths),'grant_id':self.nonce,
                'commands_autoapproved':False,'search_first':'local_advisory' if self.mode=='yolo_plus' else 'not_requested'}

    def attach(self,store,session_id):
        with _GRANT_LOCK:
            if _ISSUED.get(self.nonce) is not self or self in _ATTACHED:raise AutonomyError('Auto-edit grant cannot transfer to another Agent or resume')
            row=store.load(session_id)
            if session_id!=self.session_id or row['root']!=self.root or _root_identity(self.root)!=self.root_identity:
                raise AutonomyError('Auto-edit grant belongs to another session or project')
            _ATTACHED.add(self)


def issue_autonomy_grant(store,session_id,*,mode,write_paths):
    """Explicit trusted caller API. Not registered as a model tool; no execution."""
    if mode not in ('yolo','yolo_plus'):raise AutonomyError('Auto-edit mode must be yolo or yolo_plus')
    if type(write_paths) not in (tuple,list) or not 1<=len(write_paths)<=128:
        raise AutonomyError('Select between 1 and 128 exact ordinary source paths')
    paths=tuple(write_paths)
    if any(not isinstance(name,str) for name in paths):raise AutonomyError('Invalid auto-edit path')
    if len(set(paths))!=len(paths):raise AutonomyError('Duplicate auto-edit path')
    for name in paths:
        try:_path_allowed(name)
        except (ValueError,RuntimeError):raise AutonomyError('Path is outside the ordinary-source auto-edit scope') from None
    row=store.load(session_id);root=str(Path(row['root']).absolute())
    runtime=Path(__file__).resolve().parent
    for name in paths:
        target=Path(root)/name
        if target==runtime or runtime in target.parents:
            raise AutonomyError('Assistant runtime is outside auto-edit scope')
    grant=AutonomyGrant(mode,session_id,root,_root_identity(root),paths,uuid.uuid4().hex)
    with _GRANT_LOCK:_ISSUED[grant.nonce]=grant
    return grant


def _needs_plain_metadata(name, layout):
    # The ordinary file tools do not use Office's APFS transaction. Their
    # exact-file grant has its own platform contract, including postconditions.
    if sys.platform == 'linux':
        return True
    if sys.platform == 'darwin' and name == 'write_file' and layout is not None:
        return False
    raise AutonomyError('File action requires ordinary permission handling on this platform')


def _proof(core,name,args):
    from .working_snapshot import _read_regular,require_plain_ancestors,no_links
    path=core.root/args['path'];no_links(path)
    layout=core._managed_layout
    if _needs_plain_metadata(name, layout):
        require_plain_ancestors(core.root,[args['path']])
    else:
        # Only creation in the reviewed private namespace is auto-authorized.
        layout.validate();layout.contains(path)
    directories=[]
    current=core.root
    for part in (None,*Path(args['path']).parts[:-1]):
        if part is not None:current=current/part
        no_links(current)
        fd=os.open(current,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW)
        try:
            s=os.fstat(fd)
            if s.st_uid!=platform_compat.getuid() or s.st_gid!=platform_compat.getgid() or s.st_mode&0o7000 or getattr(s,'st_flags',0):
                raise AutonomyError('Auto-edit parent ownership or flags unavailable')
            directories.append((s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_gid,getattr(s,'st_flags',0)))
        finally:os.close(fd)
    if name=='write_file':
        if os.path.lexists(path):raise AutonomyError('Auto-create target already exists')
        file=None
        predicted=args['content'].encode('utf-8')
    else:
        data,mode=_read_regular(path,1024*1024,metadata=True)
        if not mode & stat.S_IWUSR:raise AutonomyError('Read-only files require ordinary permission handling')
        s=path.lstat()
        text=data.decode('utf-8')
        if '\x00' in text or text.count(args['old_text'])!=1:raise AutonomyError('Auto-edit requires an exact unique text match')
        predicted=text.replace(args['old_text'],args['new_text'],1).encode('utf-8')
        file=(_sha(data),mode,s.st_dev,s.st_ino,s.st_mtime_ns,s.st_ctime_ns,s.st_size)
    if len(predicted)>1024*1024:raise AutonomyError('Auto-edit exceeds its file limit')
    return (tuple(directories),file,_sha(predicted))


def validate_executor(tools,custom_executor=None):
    from .attempts import continuation_executor
    core=continuation_executor(tools)
    if (core is None or custom_executor is not None or core.allow_write or core.allow_command
            or not _intact()):
        raise AutonomyError('Bounded auto-edit requires unchanged builtin tools without broad allow flags')
    return core


def _builtin(core,name):
    from .attempts import _PINNED_HANDLERS,_PINNED_EXECUTE
    handler=core._tools.get(name,(None,None))[1]
    if (getattr(handler,'__self__',None) is not core or
            getattr(handler,'__func__',None) is not _PINNED_HANDLERS.get(name) or
            getattr(core.execute,'__func__',None) is not _PINNED_EXECUTE):
        raise AutonomyError('Auto-edit requires its original builtin handler')


class _Authorization:
    def __init__(self,agent,core,grant,name,args,action_id,proof):
        self.agent=agent;self.core=core;self.grant=grant;self.name=name
        self.arguments=_json(args);self.action_id=action_id;self.proof=proof
        self.owner=agent._owner;self.used=False;self.lock=threading.Lock()
        self.layout=core._managed_layout
        self.grant_identity=(grant.mode,grant.session_id,grant.root,grant.root_identity,grant.paths,grant.nonce)

    def revalidate(self,core,name,args):
        from .attempts import assert_owner,continuation_executor,digest,runtime_digest
        if self.agent.autonomy is not self.grant or self.agent._autonomy_original is not self.grant:
            raise AutonomyError('Auto-edit grant was revoked or replaced')
        if (core is not self.core or name!=self.name or _json(args)!=self.arguments
                or continuation_executor(self.agent.tools) is not core or not _intact()):
            raise AutonomyError('Auto-edit action or runtime changed')
        if (self.grant.mode,self.grant.session_id,self.grant.root,self.grant.root_identity,self.grant.paths,self.grant.nonce)!=self.grant_identity:
            raise AutonomyError('Auto-edit grant changed')
        validate_executor(self.agent.tools,self.agent.tool_executor)
        if core._managed_layout is not self.layout:raise AutonomyError('Auto-edit managed scope changed')
        if self.layout is not None and type(self.layout) is not _managed.ManagedLayout:
            raise AutonomyError('Auto-edit managed scope is invalid')
        _builtin(core,name)
        if name not in ('write_file','edit_file') or args.get('path') not in self.grant.paths:
            raise AutonomyError('Auto-edit action is outside its exact file grant')
        _path_allowed(args['path'])
        with _GRANT_LOCK:
            if _ISSUED.get(self.grant.nonce) is not self.grant or self.grant not in _ATTACHED:
                raise AutonomyError('Auto-edit grant is not attached to this runtime')
        if self.grant.session_id!=self.agent.session_id:raise AutonomyError('Auto-edit session changed')
        if self.agent.cancel_event.is_set():raise AutonomyError('Auto-edit cancelled')
        with self.agent.store._lock:
            assert_owner(self.agent.store,self.owner)
            row=self.agent.journal._get(self.action_id)
            if (row['state']!='started' or row['tool_name']!=name or _json(json.loads(row['arguments']))!=self.arguments
                    or row['schema_hash']!=digest(core._tools[name][0]) or row['runtime_hash']!=runtime_digest()):
                raise AutonomyError('Auto-edit journal action changed')
        if _root_identity(self.grant.root)!=self.grant.root_identity or str(core.root)!=self.grant.root:
            raise AutonomyError('Auto-edit root changed')
        if _proof(core,name,args)!=self.proof:raise AutonomyError('Auto-edit file state changed')

    def authorize(self,core,name,args):
        with self.lock:
            if self.used:raise AutonomyError('Auto-edit authorization was already consumed')
            self.revalidate(core,name,args)
            with _GRANT_LOCK:
                consumed=_CONSUMED.setdefault(self.grant,set())
                key=(self.owner.generation,self.action_id)
                if key in consumed:raise AutonomyError('Auto-edit action authorization was already consumed')
                consumed.add(key)
            payload={'schema_version':1,'grant_id':self.grant.nonce,'mode':self.grant.mode,
                     'action_id':self.action_id,'tool':name,'arguments_sha256':_sha(self.arguments.encode()),
                     'decision':'allow_exact_local_edit','reason':'explicit_caller_file_grant'}
            self.agent.store.record(self.agent.session_id,kind='autonomy.decision',payload=payload,owner=self.owner)
            self.agent._notify('autonomy.decision',payload)
            self.revalidate(core,name,args)
            self.used=True
            return True


    def verify_effect(self,core,name,args):
        from .attempts import assert_owner
        from .working_snapshot import _read_regular,require_plain_ancestors
        # No replay or rollback if publication happened but proof is unavailable.
        if (not self.used or not _intact() or self.agent.autonomy is not self.grant
                or self.agent._autonomy_original is not self.grant):
            raise AutonomyError('Auto-edit postcondition authority or runtime unavailable')
        with self.agent.store._lock:assert_owner(self.agent.store,self.owner)
        if _root_identity(self.grant.root)!=self.grant.root_identity:raise AutonomyError('Auto-edit root changed')
        if self.layout is not None:self.layout.validate()
        metadata = _needs_plain_metadata(name, self.layout)
        if metadata:require_plain_ancestors(core.root,[args['path']])
        data,mode=_read_regular(core.root/args['path'],1024*1024,metadata=metadata)
        if _sha(data)!=self.proof[2]:raise AutonomyError('Auto-edit postimage differs')
        if name=='edit_file' and mode!=self.proof[1][1]:raise AutonomyError('Auto-edit permissions differ')
        if name=='write_file' and mode&0o077:raise AutonomyError('Auto-created file is not private')


def execute_autonomous(agent,name,args,action_id):
    """Return None for normal permission handling. Never alters allow_* flags."""
    from .attempts import continuation_executor,assert_owner,BUILTINS
    grant=agent.autonomy
    if grant is not agent._autonomy_original:raise AutonomyError('Auto-edit grant changed after selection')
    if grant is None:return None
    core=validate_executor(agent.tools,agent.tool_executor)
    def normal(reason):
        payload={'schema_version':1,'grant_id':grant.nonce,'mode':grant.mode,'action_id':action_id,
                 'tool':name,'arguments_sha256':_sha(_json(args).encode()),
                 'decision':'unchanged_tool_policy','reason':reason}
        owner=agent._owner
        agent.store.record(agent.session_id,kind='autonomy.decision',payload=payload,owner=owner)
        agent._notify('autonomy.decision',payload)
        with agent.store._lock:assert_owner(agent.store,owner)
        validate_executor(agent.tools,agent.tool_executor)
        if name in BUILTINS:_builtin(core,name)
        return None
    if agent.tool_executor is not None or name not in ('write_file','edit_file'):
        return normal('outside_auto_edit_capability')
    # Whole-file overwrite and replace-all are outside the reviewed exact-edit proof: ordinary permission applies.
    if isinstance(args,dict) and (args.get('overwrite') is True or args.get('replace_all') is True):
        return normal('outside_auto_edit_capability')
    _builtin(core,name)
    arguments=copy.deepcopy(args)
    if arguments.get('path') not in grant.paths:return normal('outside_exact_path_grant')
    _path_allowed(arguments['path'])
    from .attempts import require_safe_approval,RecoveryRequired
    try:require_safe_approval(arguments)
    except RecoveryRequired:
        normal('sensitive_or_unreviewable_arguments')
        return _json({'ok':False,'error':{'code':'autonomy_boundary','message':'This action is unavailable for bounded auto-edit; no file was changed.'}})
    try:proof=_proof(core,name,arguments)
    except (OSError,ValueError,RuntimeError,TypeError):return normal('metadata_or_path_proof_unavailable')
    permit=_Authorization(agent,core,grant,name,arguments,action_id,proof)
    return core.execute(name,arguments,_autonomy=permit)


def _intact():
    if _sha(Path(__file__).read_bytes())!=_SOURCE_HASH:return False
    if any(globals().get(n) is not f or f.__code__ is not c for n,(f,c) in _FUNCTIONS.items()):return False
    for cls,members in _CLASSES.items():
        if set(vars(cls))!=set(members) or any(vars(cls)[n] is not value for n,value in members.items()):return False
    if any(f.__code__ is not c for f,c in _METHOD_CODES):return False
    if (_SUFFIXES,_RESERVED,PLUS_INSTRUCTION)!=_CONSTANTS:return False
    for module,functions in _DEPENDENCY_FUNCTIONS.items():
        if any(getattr(module,n,None) is not f or f.__code__ is not c for n,(f,c) in functions.items()):return False
    from .attempts import runtime_digest
    if not runtime_digest():return False
    return True

_GRANT_LOCK=threading.Lock()
_ISSUED=weakref.WeakValueDictionary()
_ATTACHED=weakref.WeakSet()
_CONSUMED=weakref.WeakKeyDictionary()
_SOURCE_HASH=_sha(Path(__file__).read_bytes())
_FUNCTIONS={n:(v,v.__code__) for n,v in list(globals().items()) if isinstance(v,types.FunctionType)}
_CLASSES={cls:dict(vars(cls)) for cls in (AutonomyGrant,_Authorization,_managed.ManagedLayout)}

_METHOD_CODES=tuple((v,v.__code__) for cls in _CLASSES for v in vars(cls).values() if isinstance(v,types.FunctionType))
_CONSTANTS=(_SUFFIXES,_RESERVED,PLUS_INSTRUCTION)

_DEPENDENCY_FUNCTIONS={module:{n:(v,v.__code__) for n,v in vars(module).items() if isinstance(v,types.FunctionType)}
                       for module in (_snapshot,_managed,_darwin_acl)}
