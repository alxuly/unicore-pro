"""Explicit managed content-only copies. Not original metadata preservation or a sandbox."""
from . import platform_compat
import contextlib
import contextvars
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import uuid
from .darwin_acl import initialize_fresh_root_acl, verify_zero_acl

MARKER='.unicore-managed.json'
_PRIVATE_ENV={'HOME':'home','XDG_CONFIG_HOME':'config','XDG_CACHE_HOME':'cache','XDG_DATA_HOME':'data','XDG_STATE_HOME':'local-state','XDG_RUNTIME_DIR':'runtime'}
_IO_SCOPE=contextvars.ContextVar('unicore_managed_io',default=None)

class ManagedWorkspaceError(ValueError):
    pass


def _identity(info):
    return [info.st_dev,info.st_ino,getattr(info,'st_birthtime_ns',int(getattr(info,'st_birthtime',0)*1_000_000_000))]


def _canonical(path):
    path=Path(path).absolute()
    if path.resolve()!=path:raise ManagedWorkspaceError('Managed path is redirected')
    return path


def _directory(fd):
    info=os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o700 or info.st_uid!=platform_compat.getuid() or info.st_gid!=platform_compat.getgid() or getattr(info,'st_flags',0):
        raise ManagedWorkspaceError('Managed directory ownership or protection changed')
    return info


def _read_marker(fd):
    handle=os.open(MARKER,os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK,dir_fd=fd)
    try:
        before=os.fstat(handle)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_uid!=platform_compat.getuid() or before.st_gid!=platform_compat.getgid() or stat.S_IMODE(before.st_mode)!=0o600 or before.st_size>8192:
            raise ManagedWorkspaceError('Managed registry is invalid')
        raw=os.read(handle,8193)
        after=os.fstat(handle)
        if len(raw)>8192 or (before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
            raise ManagedWorkspaceError('Managed registry changed during reading')
        return raw
    finally:os.close(handle)


@dataclass(frozen=True)
class ManagedLayout:
    namespace:Path
    project:Path
    state:Path
    tmp:Path
    namespace_id:str
    registry_sha256:str
    _creating:bool=False

    def validate(self):
        current=_open_layout(self.namespace,self._creating)
        if current!=self:raise ManagedWorkspaceError('Managed registry changed; no automatic continuation')
        return self

    def contains(self,path):
        path=_canonical(path)
        if path!=self.namespace and self.namespace not in path.parents:
            raise ManagedWorkspaceError('Path escapes managed namespace')
        nearest=path
        while not nearest.exists() and nearest!=self.namespace:nearest=nearest.parent
        if nearest.stat().st_dev!=self.namespace.stat().st_dev:
            raise ManagedWorkspaceError('Managed path crosses a filesystem boundary')
        return path


def open_managed_layout(namespace):
    return _open_layout(namespace,False)


def _open_layout(namespace,allow_creating):
    root=_canonical(namespace)
    fd=os.open(root,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW)
    try:
        info=_directory(fd);verify_zero_acl(fd)
        raw=_read_marker(fd)
        try:value=json.loads(raw)
        except (ValueError,RecursionError):raise ManagedWorkspaceError('Managed registry is invalid') from None
        if (not isinstance(value,dict) or set(value)!={'schema_version','namespace_id','root','children','scope','stage','environment'} or
            value['stage'] not in (('creating','ready') if allow_creating else ('ready',)) or value['schema_version']!=1 or value['scope']!='managed_content_copy_only' or
            value['root']!=_identity(info) or not isinstance(value['namespace_id'],str) or
            len(value['namespace_id'])!=32 or any(c not in '0123456789abcdef' for c in value['namespace_id']) or
            not isinstance(value['children'],dict) or set(value['children'])!={'project','state','tmp'} or
            not isinstance(value['environment'],dict) or set(value['environment'])!=set(_PRIVATE_ENV.values())):
            raise ManagedWorkspaceError('Managed namespace identity does not match its registry')
        for name,expected in value['children'].items():
            child=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=fd)
            try:
                if _identity(_directory(child))!=expected:raise ManagedWorkspaceError('Managed component identity changed')
            finally:os.close(child)
        state_fd=os.open('state',os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=fd)
        try:
            for name,expected in value['environment'].items():
                child=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=state_fd)
                try:
                    if _identity(_directory(child))!=expected:raise ManagedWorkspaceError('Managed environment directory changed')
                finally:os.close(child)
        finally:os.close(state_fd)
        if _identity(root.stat())!=_identity(info):raise ManagedWorkspaceError('Managed root pathname changed')
        return ManagedLayout(root,root/'project',root/'state',root/'tmp',value['namespace_id'],hashlib.sha256(raw).hexdigest(),value['stage']=='creating')
    except OSError:
        raise ManagedWorkspaceError('Managed namespace cannot be verified') from None
    finally:os.close(fd)


def _scope_marker(ancestor):
    try:
        (ancestor/MARKER).lstat()
        return True
    except (FileNotFoundError,NotADirectoryError):
        return False


def scope_for(path):
    # Discovery is read-only and must not apply managed-only canonical rules to
    # ordinary paths (including standard OS aliases). Both chains matter:
    # lexical ancestors catch exits from a namespace, resolved ones catch entry.
    path=Path(path).absolute()
    lexical=(path,*path.parents)
    candidates=[ancestor for ancestor in lexical if _scope_marker(ancestor)]
    resolved=path.resolve()
    for ancestor in (resolved,*resolved.parents):
        if ancestor not in lexical and _scope_marker(ancestor):candidates.append(ancestor)
    if not candidates:return None
    path=_canonical(path)
    for ancestor in candidates:
        active=_IO_SCOPE.get()
        layout=active.validate() if active is not None and active.namespace==ancestor else open_managed_layout(ancestor)
        layout.contains(path)
        return layout
    return None


def temporary_root(path=None):
    layout=scope_for(path) if path is not None else None
    layout=layout or _IO_SCOPE.get()
    if layout is None:return None
    layout.validate()
    return str(layout.tmp)


@contextlib.contextmanager
def io_scope(layout):
    layout.validate();token=_IO_SCOPE.set(layout)
    try:yield
    finally:_IO_SCOPE.reset(token)


def trusted_git():
    """Managed implicit Git never resolves caller-controlled PATH entries."""
    executable=Path('/usr/bin/git')
    _verify_system_git(executable)
    return str(executable)


def _verify_system_git(executable):
    try:
        for path in (Path('/'),Path('/usr'),Path('/usr/bin'),executable):
            info=path.lstat()
            expected=stat.S_ISREG(info.st_mode) if path==executable else stat.S_ISDIR(info.st_mode)
            if not expected or info.st_uid!=0 or info.st_mode & 0o022:
                raise ManagedWorkspaceError('Trusted system Git is unavailable')
        if not os.access(executable,os.X_OK):
            raise ManagedWorkspaceError('Trusted system Git is unavailable')
    except OSError:
        raise ManagedWorkspaceError('Trusted system Git is unavailable') from None
    return str(executable)


def managed_child_environment(layout,environment):
    layout.validate()
    result={name:value for name,value in environment.items() if not name.startswith('GIT_') and name not in ('TMPDIR','TMP','TEMP','SQLITE_TMPDIR','UNICORE_MANAGED_NAMESPACE')}
    for name in ('TMPDIR','TMP','TEMP','SQLITE_TMPDIR'):result[name]=str(layout.tmp)
    for name,relative in _PRIVATE_ENV.items():result[name]=str(layout.state/relative)
    result['UNICORE_MANAGED_NAMESPACE']=str(layout.namespace)
    return result


def validate_managed_session(layout,project,state):
    layout.validate()
    if _canonical(project)!=layout.project or _canonical(state)!=layout.state:
        raise ManagedWorkspaceError('Managed sessions require their fixed project and private state')
    if (any(os.environ.get(name)!=str(layout.tmp) for name in ('TMPDIR','TMP','TEMP','SQLITE_TMPDIR')) or
        any(os.environ.get(name)!=str(layout.state/relative) for name,relative in _PRIVATE_ENV.items()) or
        Path(tempfile.gettempdir()).resolve()!=layout.tmp):
        raise ManagedWorkspaceError('Managed session must start in a fresh process with private temporary paths')


def bind_managed_session(store,session_id,layout,*,resumed):
    layout.validate()
    if not store.private_files or Path(store.path).resolve()!=layout.state/'sessions.sqlite3' or Path(store.load(session_id)['root']).resolve()!=layout.project:
        raise ManagedWorkspaceError('Managed session storage or project binding differs')
    payload={'scope':'managed_content_copy_only','namespace_id':layout.namespace_id,'registry_sha256':layout.registry_sha256,'project':str(layout.project)}
    records=[event['payload'] for event in store.events(session_id) if event['kind']=='managed.scope']
    if records:
        if len(records)!=1 or records[0]!=payload:raise ManagedWorkspaceError('Managed session scope changed')
    elif resumed:
        raise ManagedWorkspaceError('Session has no managed namespace receipt')
    else:store.event(session_id,'managed.scope',payload)


def create_managed_copy(source,destination):
    source=_canonical(source);root=_canonical(destination)
    if not source.is_dir() or root==source or source in root.parents or root in source.parents:
        raise ManagedWorkspaceError('Managed destination must be fresh and outside the source project')
    source_info=source.stat()
    for ancestor in (root.parent,*root.parent.parents):
        observed=ancestor.stat()
        if (observed.st_dev,observed.st_ino)==(source_info.st_dev,source_info.st_ino):
            raise ManagedWorkspaceError('Managed destination cannot be inside a source alias')
    parent=os.open(root.parent,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW)
    fd=None
    try:
        os.mkdir(root.name,0o700,dir_fd=parent)
        fd=os.open(root.name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=parent)
        info=_directory(fd)
        initialize_fresh_root_acl(fd)
        if _identity(root.stat())!=_identity(info):raise ManagedWorkspaceError('Fresh namespace pathname changed')
        verify_zero_acl(fd)
        children={}
        for name in ('project','state','tmp'):
            verify_zero_acl(fd);_directory(fd)
            os.mkdir(name,0o700,dir_fd=fd)
            child=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=fd)
            try:children[name]=_identity(_directory(child))
            finally:os.close(child)
        environment={}
        state_fd=os.open('state',os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=fd)
        try:
            for name in _PRIVATE_ENV.values():
                verify_zero_acl(fd);_directory(fd)
                os.mkdir(name,0o700,dir_fd=state_fd)
                child=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=state_fd)
                try:environment[name]=_identity(_directory(child))
                finally:os.close(child)
        finally:os.close(state_fd)
        record={'environment':environment,'schema_version':1,'namespace_id':uuid.uuid4().hex,'root':_identity(info),'children':children,'scope':'managed_content_copy_only','stage':'creating'}
        marker=os.open(MARKER,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW,0o600,dir_fd=fd)
        with os.fdopen(marker,'wb') as stream:
            stream.write(json.dumps(record,sort_keys=True).encode());stream.flush();os.fsync(stream.fileno())
        layout=_open_layout(root,True)
        from .working_snapshot import capture_source,git
        with io_scope(layout):
            first=capture_source(source,layout)
            for name,(mode,data) in first['files'].items():
                layout.validate();path=layout.project/name
                path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                handle=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW,0o600)
                with os.fdopen(handle,'wb') as stream:
                    stream.write(data);stream.flush();platform_compat.fchmod(stream.fileno(),mode);os.fsync(stream.fileno())
            if capture_source(source,layout)['fingerprint']!=first['fingerprint']:
                raise ManagedWorkspaceError('Source changed during managed copy; copied project is incomplete')
            git(layout.project,'-c','init.templateDir=','init',private=True)
            git(layout.project,'add','--force','--all',private=True)
            git(layout.project,'-c','user.name=unicore managed','-c','user.email=managed@localhost.invalid','commit','--allow-empty','-m','Managed content copy; original history and metadata not copied',private=True)
        layout.validate()
        record['stage']='ready'
        marker=os.open(MARKER+'.ready',os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW,0o600,dir_fd=fd)
        with os.fdopen(marker,'wb') as stream:
            stream.write(json.dumps(record,sort_keys=True).encode());stream.flush();os.fsync(stream.fileno())
        os.replace(MARKER+'.ready',MARKER,src_dir_fd=fd,dst_dir_fd=fd);os.fsync(fd)
        return open_managed_layout(root)
    finally:
        if fd is not None:os.close(fd)
        os.close(parent)


def find_managed_layout(project):
    return scope_for(project)


def _git_metadata(path,limit):
    fd=os.open(path,os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=platform_compat.getuid() or info.st_size>limit:
            raise ManagedWorkspaceError('Managed Git metadata is invalid')
        raw=os.read(fd,limit+1)
        if len(raw)>limit:raise ManagedWorkspaceError('Managed Git metadata exceeds bound')
        return raw
    finally:os.close(fd)


def validate_git_paths(root):
    layout=scope_for(root)
    if layout is None:return None
    layout.validate();root=layout.contains(root)
    gitdir=root/'.git'
    if gitdir.is_file():
        raw=_git_metadata(gitdir,4096)
        if len(raw)>4096 or not raw.startswith(b'gitdir: ') or raw.count(b'\n')>1:
            raise ManagedWorkspaceError('Managed Git directory binding is invalid')
        candidate=Path(os.fsdecode(raw[8:].strip()))
        gitdir=candidate if candidate.is_absolute() else root/candidate
        gitdir=layout.contains(gitdir.absolute())
    elif gitdir.is_symlink():raise ManagedWorkspaceError('Managed Git directory is redirected')
    elif not gitdir.exists():
        if (root/'HEAD').exists() and (root/'objects').is_dir():gitdir=root
        else:return layout
    gitdir=layout.contains(gitdir)
    common=gitdir
    if (gitdir/'commondir').exists():
        raw=_git_metadata(gitdir/'commondir',4096)
        if len(raw)>4096:raise ManagedWorkspaceError('Managed Git common directory binding is invalid')
        candidate=Path(os.fsdecode(raw.strip()))
        common=layout.contains(Path(os.path.normpath(str(candidate if candidate.is_absolute() else gitdir/candidate))))
    for base in {gitdir,common}:
        pending=[base];entries=0
        while pending:
            directory=pending.pop()
            with os.scandir(directory) as stream:
                for entry in stream:
                    entries+=1
                    if entries>40000:raise ManagedWorkspaceError('Managed Git metadata traversal exceeds bound')
                    observed=entry.stat(follow_symlinks=False)
                    if observed.st_dev!=layout.namespace.stat().st_dev:raise ManagedWorkspaceError('Managed Git metadata crosses a filesystem boundary')
                    if stat.S_ISDIR(observed.st_mode):pending.append(Path(entry.path))
                    elif not stat.S_ISREG(observed.st_mode) or observed.st_nlink!=1:
                        raise ManagedWorkspaceError('Managed Git metadata contains links or special files')
        for relative in ('objects/info/alternates','objects/info/http-alternates'):
            path=base/relative
            if path.exists() or path.is_symlink():raise ManagedWorkspaceError('Managed Git alternates are not supported')
        for relative in ('config','config.worktree'):
            path=base/relative
            if not path.exists():continue
            layout.contains(path)
            raw=_git_metadata(path,65536)
            if len(raw)>65536:raise ManagedWorkspaceError('Managed Git configuration exceeds bound')
            _check_git_config(layout,path)
    return layout


def _check_git_config(layout,path):
    import subprocess
    names=('PATH','HOME','USER','LOGNAME','LANG','LC_ALL','LC_CTYPE')
    env={name:os.environ[name] for name in names if name in os.environ}
    env.update(PATH='/usr/bin:/bin',GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,GIT_TERMINAL_PROMPT='0',
               TMPDIR=str(layout.tmp),TMP=str(layout.tmp),TEMP=str(layout.tmp))
    with tempfile.TemporaryFile(dir=layout.tmp) as output,tempfile.TemporaryFile(dir=layout.tmp) as errors:
        result=subprocess.run([trusted_git(),'config','--file',str(path),'--no-includes','--null','--list'],
                              cwd=layout.tmp,env=env,stdout=output,stderr=errors,timeout=30)
        if result.returncode!=0:raise ManagedWorkspaceError('Managed Git configuration cannot be parsed')
        output.seek(0);data=output.read(131073)
    if len(data)>131072:raise ManagedWorkspaceError('Managed Git configuration exceeds bound')
    allowed={'core.repositoryformatversion','core.filemode','core.bare','core.logallrefupdates',
             'core.ignorecase','core.precomposeunicode','core.autocrlf','core.attributesfile',
             'core.hookspath','core.fsmonitor','user.name','user.email','gc.auto','maintenance.auto',
             'extensions.worktreeconfig'}
    rows=data.split(b'\0')
    if rows[-1]!=b'' or len(rows)>513:raise ManagedWorkspaceError('Managed Git configuration is invalid')
    for row in rows[:-1]:
        key,separator,value=row.partition(b'\n')
        try:key=key.decode('ascii').lower()
        except UnicodeError:raise ManagedWorkspaceError('Managed Git configuration is invalid') from None
        if key not in allowed:raise ManagedWorkspaceError('Managed Git configuration contains unsupported settings')
        if key in ('core.hookspath','core.attributesfile') and value!=os.fsencode(os.devnull):
            raise ManagedWorkspaceError('Managed Git external paths are not supported')
        if key=='core.fsmonitor' and value.lower()!=b'false':
            raise ManagedWorkspaceError('Managed Git helpers are not supported')
