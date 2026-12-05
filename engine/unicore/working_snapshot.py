"""Bounded private working-tree baselines, not commits to the user's repository.

No alternates/history, credentials, replay or automatic rollback. Optimistic
before/after checks do not make concurrent external writers atomic.
"""
from . import platform_compat
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import subprocess
import tempfile
import unicodedata
import uuid

# 2.12 «офис падает на обходе дерева»: 5 000 files / 32 MB refused ordinary projects, and the walk ran one git
# process per entry. The bounds now fit real projects; the walk asks git once for what is ignored.
MAX_BYTES = 384 * 1024 * 1024
MAX_FILES = 60000
MAX_INDEX = 64 * 1024 * 1024
MAX_PATH_BYTES = 8 * 1024 * 1024
MAX_WALK = 400000           # directory entries looked at (ignored trees are never entered)
GIT_TIMEOUT = 600


class SnapshotError(RuntimeError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',', ':'),ensure_ascii=False).encode()).hexdigest()


def git(root,*args,input=None,index=None,worktree=None,private=False,allowed=(0,)):
    from .managed_workspace import temporary_root,validate_git_paths,trusted_git
    managed=validate_git_paths(root);temporary=temporary_root(root)
    names=('PATH','HOME','USER','LOGNAME','TMPDIR','TMP','TEMP','LANG','LC_ALL','LC_CTYPE')
    if platform_compat.IS_WINDOWS:
        env=platform_compat.child_environment()   # Git for Windows needs SYSTEMROOT, PATHEXT, USERPROFILE…
    else:
        env={name:os.environ[name] for name in names if name in os.environ}
    env.update(GIT_OPTIONAL_LOCKS='0',GIT_TERMINAL_PROMPT='0')
    if private or managed is not None:
        env.update(GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,GIT_ATTR_NOSYSTEM='1',
                   GIT_AUTHOR_NAME='unicore snapshot',GIT_AUTHOR_EMAIL='snapshot@localhost.invalid',
                   GIT_COMMITTER_NAME='unicore snapshot',GIT_COMMITTER_EMAIL='snapshot@localhost.invalid')
    if temporary is not None:
        env.update(PATH='/usr/bin:/bin',TMPDIR=temporary,TMP=temporary,TEMP=temporary)
    if index is not None:env['GIT_INDEX_FILE']=str(index)
    command=[trusted_git() if temporary is not None else 'git','--no-pager','-c','core.hooksPath='+os.devnull,'-c','core.fsmonitor=false','-c','core.longpaths=true',
             '-c','commit.gpgsign=false','-c','tag.gpgsign=false','-C',str(root)]
    if worktree is not None:command+=['--work-tree='+str(worktree)]
    with tempfile.TemporaryFile(dir=temporary) as output,tempfile.TemporaryFile(dir=temporary) as error:
        try:
            done=subprocess.run(command+list(args),input=input,stdout=output,stderr=error,env=env,timeout=GIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            verb=next((a for a in args if not a.startswith('-')),'')
            raise SnapshotError('Working snapshot Git operation timed out (git '+verb+', '+str(GIT_TIMEOUT)+' s); parent '
                                'files were not reset. Проект слишком большой для частной копии: добавьте сборки и '
                                'зависимости в .gitignore или сделайте коммит — чистое дерево копируется без этого шага.') from None
        if done.returncode not in allowed:
            error.seek(0)
            said=' '.join(error.read(600).decode('utf-8','replace').split())[:200]
            verb=next((a for a in args if not a.startswith('-')),'')
            hint=''
            if 'too big' in said or 'Filename too long' in said:
                hint=(' Путь к папке состояния Unicore слишком длинный для Git на Windows (%d знаков): задайте переменную '
                      'UNICORE_HOME с коротким путём, например C:\\uc, и запустите снова.'%len(str(root)))
            raise SnapshotError('Working snapshot Git operation refused; parent files were not reset'+
                                (' (git '+verb+': '+said+')' if said else '')+hint)
        output.seek(0);data=output.read(MAX_INDEX+1)
        if len(data)>MAX_INDEX:raise SnapshotError('Working snapshot Git evidence exceeds bound')
        return data


PRIVATE={'.unicore','.state','.omx','.superpowers','.venv','venv','node_modules','__pycache__','.git','.env','.ssh','.aws','.gnupg','.netrc','.npmrc','credentials','secrets',
         'credentials.json','auth.json','id_rsa','id_ed25519','private.key'}


def _plain_shape(name):
    if (not isinstance(name,str) or not name or len(os.fsencode(name))>512 or
            name.startswith('/') or '\\' in name or any(p in ('','.','..') for p in name.split('/')) or
            any(unicodedata.category(c) in ('Cc','Cf','Cs') for c in name)):
        raise SnapshotError('Working snapshot contains an unsupported path')


def is_private(name):
    """Secrets, environments and dependencies: never copied to an executor, never written by one."""
    parts=[part.lower() for part in name.split('/')]
    return any(p in PRIVATE or p.startswith('.env.') or p.endswith(('.pem','.key','.p12','.pfx')) for p in parts)


def safe_path(name):
    _plain_shape(name)
    if is_private(name):
        raise SnapshotError('Working snapshot contains a private path; no files were delegated')


def no_links(path):
    if platform_compat.IS_WINDOWS:
        # Windows paths are case-insensitive; resolve() also follows junctions and other reparse points.
        if os.path.normcase(str(path.resolve()))!=os.path.normcase(str(Path(os.path.abspath(path)))):
            raise SnapshotError('Working snapshot path is redirected')
        return
    if path.resolve()!=path:
        raise SnapshotError('Working snapshot path is redirected')


def _windows_plain_directory(path):
    """Windows: a real directory, not a junction/symlink (no directory descriptors there; path-based check)."""
    try:
        info=os.lstat(path)
    except OSError:
        raise SnapshotError('Publication directory metadata could not be verified') from None
    if not stat.S_ISDIR(info.st_mode) or platform_compat.is_link_like(path):
        raise SnapshotError('Publication directory has unsupported ownership or flags')


def require_metadata_capability(fd=None):
    # Linux exposes filesystem ACLs through system.posix_acl_* xattrs. Darwin
    # ACLs are separate: absence of Python listxattr is NOT evidence of no ACL.
    # Native Darwin absence/preservation has not been established; deny rather
    # than silently strip metadata (including system provenance) on replacement.
    if sys.platform == 'darwin':
        from . import darwin_metadata
        try:
            darwin_metadata._lib()
            if fd is not None:
                darwin_metadata.entry(fd)
        except (OSError, ValueError, AttributeError):
            raise SnapshotError('Working snapshot metadata verification is unavailable on this platform') from None
        return darwin_metadata.entry
    if platform_compat.IS_WINDOWS:
        # No POSIX xattrs/ACL bits through Python on Windows; alternate data streams are not copied by this code
        # (it reads and writes file contents only). Weaker than POSIX, as documented in platform_compat.
        return lambda fd: []
    if sys.platform != 'linux':
        raise SnapshotError('Working snapshot metadata verification is unavailable on this platform')
    query = getattr(os,'listxattr',None)
    if not callable(query):
        raise SnapshotError('Working snapshot metadata verification is unavailable')
    if fd is not None:
        try:
            names = query(fd)
        except (OSError,TypeError,ValueError,NotImplementedError):
            raise SnapshotError('Working snapshot metadata could not be verified') from None
        if not isinstance(names,list):
            raise SnapshotError('Working snapshot metadata could not be verified')
    return query


def require_plain_metadata(fd):
    query = require_metadata_capability()
    try:
        names = query(fd)
    except (OSError,TypeError,ValueError,NotImplementedError):
        raise SnapshotError('Working snapshot metadata could not be verified') from None
    if sys.platform == 'darwin':
        return names
    if not isinstance(names,list) or names:
        raise SnapshotError('Working snapshot does not support extended file metadata')


def require_plain_ancestors(root,names):
    """Preflight existing publication directories; no mkdir or metadata writes.

    A missing suffix inherits only from the last verified ancestor. This is an
    optimistic cooperating-writer guard, not a filesystem transaction.
    """
    require_metadata_capability()
    root=Path(root);no_links(root)
    names=list(names)
    if len(names)>MAX_FILES:raise SnapshotError('Publication path count exceeds bound')
    if platform_compat.IS_WINDOWS:
        _windows_plain_directory(root)
        for name in names:
            if (not isinstance(name,str) or len(os.fsencode(name))>512 or name.startswith('/') or
                    any(part in ('','.','..') for part in name.split('/'))):
                raise SnapshotError('Unsupported publication path')
            current=root
            for part in name.split('/')[:-1]:
                current=current/part
                if not os.path.lexists(current):break
                _windows_plain_directory(current)
        return
    def check(fd):
        before=os.fstat(fd)
        if (not stat.S_ISDIR(before.st_mode) or before.st_uid!=platform_compat.getuid() or
                before.st_gid!=platform_compat.getgid() or _unsupported_flags(before) or
                before.st_mode & 0o7000):
            raise SnapshotError('Publication directory has unsupported ownership or flags')
        require_plain_metadata(fd)
        after=os.fstat(fd)
        identity=lambda value:(value.st_dev,value.st_ino,value.st_uid,value.st_gid,
                               value.st_mode,getattr(value,'st_flags',0),value.st_ctime_ns)
        if identity(before)!=identity(after):
            raise SnapshotError('Publication directory metadata changed during verification')
    descriptor=None
    try:
        descriptor=os.open(root,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW)
        check(descriptor)
        for name in names:
            if (not isinstance(name,str) or len(os.fsencode(name))>512 or name.startswith('/') or
                    any(part in ('','.','..') for part in name.split('/'))):
                raise SnapshotError('Unsupported publication path')
            current=os.dup(descriptor)
            try:
                for part in name.split('/')[:-1]:
                    try:child=os.open(part,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=current)
                    except FileNotFoundError:break
                    os.close(current);current=child
                    check(current)
            finally:os.close(current)
    except OSError:
        raise SnapshotError('Publication directory metadata could not be verified') from None
    finally:
        if descriptor is not None:os.close(descriptor)


def _unsupported_flags(info):
    flags = getattr(info, 'st_flags', 0)
    if sys.platform == 'darwin' and flags:
        from .darwin_metadata import SUPPORTED_FLAGS
        return flags & ~SUPPORTED_FLAGS
    return flags


_SCOPES={}     # parent folder → its managed scope, for one capture (scope_for stats every ancestor: slow per file)


def read_regular(path,limit):
    from .managed_workspace import scope_for
    key=str(Path(path).parent)
    if key not in _SCOPES:
        if len(_SCOPES)>20000:_SCOPES.clear()
        _SCOPES[key]=scope_for(path)
    managed=_SCOPES[key]
    if managed is not None:managed.validate()
    return _read_regular(path,limit,metadata=managed is None)


def _read_regular(path,limit,*,metadata=True,record=None):
    no_links(path)
    if platform_compat.IS_WINDOWS and platform_compat.is_link_like(path):
        raise SnapshotError('Working snapshot requires bounded nonlinked regular files')
    with ExitStack() as opened:
        parent = None
        target = path
        if metadata and sys.platform == 'darwin':
            from .darwin_publish import open_directory
            parent = open_directory(path.parent)
            opened.callback(os.close, parent)
            target = path.name
        fd = os.open(target, os.O_RDONLY | getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_NONBLOCK',0) | platform_compat.O_BINARY, dir_fd=parent)
        opened.callback(os.close, fd)
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_uid!=platform_compat.getuid() or before.st_gid!=platform_compat.getgid() or (_unsupported_flags(before) if metadata else getattr(before,'st_flags',0)) or before.st_size>limit:
            raise SnapshotError('Working snapshot requires bounded nonlinked regular files')
        if metadata:
            evidence = require_plain_metadata(fd)
            if record is not None:
                record(evidence)
        with os.fdopen(fd,'rb',closefd=False) as stream:data=stream.read(limit+1)
        after=os.fstat(fd)
        current = os.stat(target, dir_fd=parent, follow_symlinks=False)
        identity=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode)
        # Windows: a stat by handle and a stat by name disagree about st_ctime (creation or change time, by Python
        # version and API) and sometimes st_mode; the same file is the same volume, file id, size and write time.
        named=(lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)) if platform_compat.IS_WINDOWS else identity
        if len(data)>limit or identity(before)!=identity(after) or named(after)!=named(current):
            raise SnapshotError('Working snapshot file changed while reading')
        if before.st_mode & 0o7000:
            raise SnapshotError('Working snapshot does not support special permission bits')
        return data, stat.S_IMODE(before.st_mode)


def paths_and_attrs(root,index):
    stage=git(root,'ls-files','--stage','-z',index=index)
    tracked=set()
    for entry in stage.split(b'\0'):
        if not entry:continue
        metadata,raw=entry.split(b'\t',1);mode,oid,number=metadata.split()
        if number!=b'0' or mode not in (b'100644',b'100755'):
            raise SnapshotError('Working snapshot does not support conflicts, links or submodules')
        tracked.add(os.fsdecode(raw))
    flags=git(root,'ls-files','-v','-z',index=index)
    if any(entry[:2]!=b'H ' for entry in flags.split(b'\0') if entry):
        raise SnapshotError('Working snapshot does not support sparse or assume-unchanged entries')
    if git(root,'config','--bool','--get','core.sparseCheckout',allowed=(0,1)).strip()==b'true':
        raise SnapshotError('Working snapshot does not support sparse checkout')
    others=git(root,'ls-files','--others','--exclude-standard','-z',index=index)
    names=sorted(tracked|set(_plain_untracked(root,[os.fsdecode(p) for p in others.split(b'\0') if p])))
    if len(names)>MAX_FILES or sum(len(os.fsencode(n)) for n in names)>MAX_PATH_BYTES:
        raise SnapshotError('Working snapshot file/path limit exceeded (%d files, limit %d). Добавьте сборки и '
                            'зависимости в .gitignore или сделайте коммит.'%(len(names),MAX_FILES))
    # 4.12 (a friend's project with an unignored .env / venv: «delegate_tasks осёкся 13+ раз подряд»): private
    # paths are left out of the executors' copy instead of refusing the whole delegation. They are not copied
    # (secrets stay home), and an executor that writes one is still refused (check_child → safe_path).
    for name in names:_plain_shape(name)
    names=[name for name in names if not is_private(name)]
    if names:
        attrs=git(root,'check-attr','-z','--stdin','text','eol','filter','ident','working-tree-encoding',
                  input=b'\0'.join(os.fsencode(n) for n in names)+b'\0',index=index)
        values=attrs.split(b'\0')[:-1]
        if len(values)%3 or any(value not in (b'unspecified',b'unset') for value in values[2::3]):
            raise SnapshotError('Working snapshot refuses active content-transform attributes')
    return names


def collect_files(root,names,reader=read_regular):
    files={};total=0
    for name in names:
        safe_path(name);path=root/name
        if path.is_symlink():raise SnapshotError('Working snapshot does not follow symlinks')
        if not path.exists():continue
        if not path.is_file():raise SnapshotError('Working snapshot contains a special file')
        data,mode=reader(path,MAX_BYTES-total);total+=len(data)
        files[name]=(mode,data)
    return files,total


def _ignored(root):
    """Everything .gitignore excludes, from one git call: directories end with «/» (their contents never listed)."""
    raw=git(root,'ls-files','-z','--others','--ignored','--exclude-standard','--directory')
    return {os.fsdecode(name) for name in raw.split(b'\0') if name}


def reject_special_entries(root, record_directory=None):
    # Git ls-files does not report FIFOs/sockets. Bound traversal, skip ignored trees (asked once, not per entry:
    # one git process per entry made a big project look hung, 2.12). Untracked links and special files that are
    # not ignored are left out of the private copy (paths_and_attrs), never copied or followed.
    ignored=_ignored(root)
    pending=[root];count=0
    while pending:
        directory=pending.pop()
        if record_directory is not None:
            record_directory(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                if directory==root and entry.name=='.git':continue
                count+=1
                if count>MAX_WALK:
                    raise SnapshotError('Working snapshot traversal bound exceeded (%d entries). Добавьте папки '
                                        'сборок и зависимостей в .gitignore — их обход пропускается.'%MAX_WALK)
                path=Path(entry.path);name=path.relative_to(root).as_posix()
                mode=entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    if name+'/' not in ignored:pending.append(path)
                    continue
                if name in ignored:continue
                if platform_compat.IS_WINDOWS and platform_compat.is_link_like(path):
                    continue                # an untracked junction: not copied (a tracked one fails in collect_files)
                if not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
                    continue                # FIFO/socket/device: never copied, never read


def _plain_untracked(root,names):
    """Untracked paths that are ordinary files: links and special files stay out of the private copy."""
    kept=[]
    for name in names:
        try:
            mode=os.lstat(os.path.join(str(root),name)).st_mode
        except OSError:
            continue
        if stat.S_ISREG(mode) and not (platform_compat.IS_WINDOWS and platform_compat.is_link_like(Path(root)/name)):
            kept.append(name)
    return kept


def ordinary_darwin(root):
    from .managed_workspace import scope_for
    return sys.platform == 'darwin' and scope_for(root) is None


def capture(root):
    _SCOPES.clear()
    if ordinary_darwin(root):
        from .darwin_metadata import bounded_reads
        with bounded_reads():
            return _capture(root, read_regular, native=True)
    return _capture(root, read_regular)


def capture_source(root,layout):
    layout.validate()
    if root==layout.namespace or layout.namespace in Path(root).parents:
        raise SnapshotError('Original source must be outside the managed copy')
    from .managed_workspace import io_scope
    with io_scope(layout):
        return _capture(root,lambda path,limit:_read_regular(path,limit,metadata=False))


def _status_evidence(status_hash, metadata):
    # Existing snapshot records keep their schema. On ordinary APFS the opaque
    # status digest additionally binds file identities and native metadata.
    return status_hash if metadata is None else digest(('darwin-status-v1', status_hash, metadata))


def _capture(root,reader,*,native=False):
    root=Path(root);no_links(root)
    metadata = {'files': {}, 'directories': {}} if native else None
    if native:
        from .darwin_publish import directory_entry
        def record_directory(directory):
            name = '' if directory == root else directory.relative_to(root).as_posix()
            try:
                evidence = directory_entry(root, name)
            except (OSError, ValueError, AttributeError):
                raise SnapshotError('Publication directory metadata could not be verified') from None
            if name and evidence.device != metadata['directories'][''].device:
                raise SnapshotError('Working snapshot cannot cross filesystem boundaries')
            metadata['directories'][name] = evidence
        reject_special_entries(root, record_directory)
    else:
        reject_special_entries(root)
    top=Path(os.fsdecode(git(root,'rev-parse','--show-toplevel')).strip()).resolve()
    if top!=root and not platform_compat.same_place(top,root):
        raise SnapshotError('Working snapshot requires the Git project root')
    index_name=os.fsdecode(git(root,'rev-parse','--git-path','index')).strip()
    index_path=Path(index_name) if Path(index_name).is_absolute() else root/index_name
    index_path=index_path.absolute()
    if native:
        def reader(path, limit):
            def record(evidence):
                if path == index_path:
                    if 'index' in metadata and metadata['index'] != evidence:
                        raise SnapshotError('Index metadata changed during capture')
                    metadata['index'] = evidence
                else:
                    if evidence.device != metadata['directories'][''].device:
                        raise SnapshotError('Working snapshot cannot cross filesystem boundaries')
                    metadata['files'][path.relative_to(root).as_posix()] = evidence
            return _read_regular(path, limit, record=record)
    index_bytes,_=reader(index_path,MAX_INDEX)
    head=git(root,'rev-parse','HEAD').decode('ascii').strip()
    branch=git(root,'symbolic-ref','--quiet','HEAD',allowed=(0,1)).decode('utf-8').strip()
    info=root.stat()
    from .managed_workspace import temporary_root
    with tempfile.TemporaryDirectory(prefix='unicore-index-read-',dir=temporary_root(root)) as temporary:
        index=Path(temporary)/'index';index.write_bytes(index_bytes)
        names=paths_and_attrs(root,index)
        files,total=collect_files(root,names,reader)
        status=git(root,'status','--porcelain=v1','-z','--untracked-files=all',index=index)
    if reader(index_path,MAX_INDEX)[0]!=index_bytes or git(root,'rev-parse','HEAD').decode('ascii').strip()!=head or git(root,'symbolic-ref','--quiet','HEAD',allowed=(0,1)).decode('utf-8').strip()!=branch:
        raise SnapshotError('Parent Git identity changed while capturing snapshot')
    state={'root':str(root),'root_identity':[info.st_dev,info.st_ino],'head':head,'branch':branch,
           'index_sha256':hashlib.sha256(index_bytes).hexdigest(),'status_sha256':_status_evidence(hashlib.sha256(status).hexdigest(), metadata),
           'files':{n:[m,hashlib.sha256(data).hexdigest()] for n,(m,data) in files.items()}}
    from .managed_workspace import scope_for
    managed=scope_for(root)
    if managed is not None:
        managed.validate()
        state['managed_scope']={'namespace_id':managed.namespace_id,'registry_sha256':managed.registry_sha256,'scope':'managed_copy_only'}
    return {'state':state,'fingerprint':digest(state),'files':files,'total_bytes':total,'index':index_bytes,'native':metadata}


def _hash_blobs(repo,contents):
    """Blob ids of contents, written into repo by one `git hash-object --stdin-paths` (was one git per file)."""
    if not contents:
        return []
    from .managed_workspace import temporary_root
    with tempfile.TemporaryDirectory(prefix='unicore-blobs-',dir=temporary_root(repo)) as folder:
        paths=[]
        for number,data in enumerate(contents):
            path=os.path.join(folder,str(number))
            with open(path,'wb') as stream:stream.write(data)
            paths.append(path)
        out=git(repo,'hash-object','-w','--no-filters','--stdin-paths',input=('\n'.join(paths)+'\n').encode(),private=True)
    blobs=[line.strip() for line in out.split(b'\n') if line.strip()]
    if len(blobs)!=len(contents):
        raise SnapshotError('Working snapshot could not store its files')
    return blobs


def build_commit(repo,files,message):
    index=repo/'snapshot-index'
    git(repo,'read-tree','--empty',index=index,private=True)
    entries=[]
    ordered=sorted(files.items())
    blobs=_hash_blobs(repo,[data for _,(_,data) in ordered])
    for (name,(mode,_)),blob in zip(ordered,blobs):
        entries.append(format(0o100755 if mode & 0o111 else 0o100644,'o').encode()+b' '+blob+b'\t'+os.fsencode(name)+b'\0')
    if entries:git(repo,'update-index','-z','--index-info',input=b''.join(entries),index=index,private=True)
    tree=git(repo,'write-tree',index=index,private=True).strip().decode('ascii')
    return git(repo,'commit-tree',tree,input=message.encode(),private=True).decode('ascii').strip()


SNAPSHOTS,REPOSITORY,SHORT='ws','r.git',12


class WorkingSnapshot:
    def __init__(self,root,runtime,snapshot_id):
        if not re.fullmatch('[0-9a-f]{32}',snapshot_id):raise SnapshotError('Invalid working snapshot identity')
        # Short names: Git for Windows refuses a repository path over ~220 characters («'$GIT_DIR' too big», found
        # by the Windows run of the tests), and this one sits deep under the state folder. Snapshots made before
        # R4.3.1 keep their old, longer names.
        self.root=Path(root);self.directory=Path(runtime)/SNAPSHOTS/snapshot_id[:SHORT]
        for older in (Path(runtime)/SNAPSHOTS/snapshot_id,Path(runtime)/'working-snapshots'/snapshot_id):
            if not self.directory.exists() and older.exists():self.directory=older
        self.repo=self.directory/(REPOSITORY if (self.directory/REPOSITORY).exists() or not (self.directory/'repository.git').exists() else 'repository.git')
        self.snapshot_id=snapshot_id
        no_links(self.directory)
        raw,_=read_regular(self.directory/'baseline.json',4*1024*1024)
        self.baseline=json.loads(raw)
        if self.baseline.get('schema_version')!=1 or self.baseline.get('snapshot_id')!=snapshot_id or self.baseline.get('state',{}).get('root')!=str(root):
            raise SnapshotError('Working snapshot binding is invalid')
        if digest(self.baseline.get('state')) != self.baseline.get('fingerprint'):
            raise SnapshotError('Working snapshot baseline digest is invalid')
        self.commit=self.baseline['commit']
        if not re.fullmatch('(?:[0-9a-f]{40}|[0-9a-f]{64})',self.commit):raise SnapshotError('Working snapshot commit is invalid')
        no_links(self.repo)
        if git(self.repo,'rev-parse',self.commit+'^{commit}',private=True).decode().strip()!=self.commit:
            raise SnapshotError('Working snapshot commit is unavailable')
    @classmethod
    def create(cls,root,runtime):
        initial=capture(root);snapshot_id=uuid.uuid4().hex
        directory=Path(runtime)/SNAPSHOTS/snapshot_id[:SHORT]
        no_links(directory);directory.mkdir(parents=True,mode=0o700)
        repo=directory/REPOSITORY
        git(directory,'-c','init.templateDir=','init','--bare',str(repo),private=True)
        for name,value in (('core.hooksPath',os.devnull),('core.fsmonitor','false'),('core.autocrlf','false'),('core.attributesFile',os.devnull),('core.logAllRefUpdates','false'),('gc.auto','0'),('maintenance.auto','false')):
            git(repo,'config',name,value,private=True)
        commit=build_commit(repo,initial['files'],'unicore private working snapshot '+snapshot_id+'\n')
        git(repo,'update-ref','refs/unicore/baseline',commit,private=True)
        if capture(root)['fingerprint']!=initial['fingerprint']:
            raise SnapshotError('Parent changed during private snapshot preparation; nothing delegated')
        record={'schema_version':1,'snapshot_id':snapshot_id,'commit':commit,'state':initial['state'],
                'fingerprint':initial['fingerprint'],'files':len(initial['files']),'total_bytes':initial['total_bytes']}
        with (directory/'baseline.json').open('xb') as stream:
            os.chmod(stream.name,0o600);stream.write(json.dumps(record,sort_keys=True).encode());stream.flush();os.fsync(stream.fileno())
        return cls(root,runtime,snapshot_id)
    def validate(self,expected=None):
        current=capture(self.root)
        if current['fingerprint']!=(expected or self.baseline['fingerprint']):
            raise SnapshotError('Parent working files, index, HEAD or branch changed; integration refused')
        return current
    def add_child(self,worktree):
        git(self.repo,'worktree','add','--detach',str(worktree),self.commit,private=True)
        for name,(mode,sha) in self.baseline['state']['files'].items():
            path=Path(worktree)/name
            data,_=read_regular(path,MAX_BYTES)
            if hashlib.sha256(data).hexdigest()!=sha:raise SnapshotError('Private checkout bytes differ from snapshot')
            os.chmod(path,mode)
    def check_child(self,worktree,paths):
        for name in paths:
            safe_path(name)
            if Path(name).name in ('.gitignore','.gitattributes'):
                raise SnapshotError('Working snapshot integration does not change ignore/attribute rules')
            path=Path(worktree)/name
            if path.exists() or path.is_symlink():
                data,mode=read_regular(path,MAX_BYTES)
                original=self.baseline['state']['files'].get(name)
                if original and bool(mode&0o111)!=bool(original[0]&0o111):
                    raise SnapshotError('Working snapshot refuses executable permission changes')
            if name not in self.baseline['state']['files']:
                ignored=git(self.root,'check-ignore','--no-index','-z','--stdin',input=os.fsencode(name)+b'\0',allowed=(0,1))
                if ignored:raise SnapshotError('Working snapshot integration cannot replace excluded ignored paths')
        capture(Path(worktree))  # Includes current attribute/type/size validation.
    def predict(self,current,patch_path):
        commit=build_commit(self.repo,current['files'],'unicore private integration prediction\n')
        worktree=self.directory/('prediction-'+uuid.uuid4().hex)
        git(self.repo,'worktree','add','--detach',str(worktree),commit,private=True)
        patch=read_regular(Path(patch_path),MAX_INDEX)[0]
        if patch:git(worktree,'apply','--binary',str(patch_path),private=True)
        predicted=capture(worktree)
        # Git stores only executable bits. Existing parent full permissions are retained;
        # new files are owner-only, never made public by the publishing umask.
        for name,(git_mode,data) in list(predicted['files'].items()):
            mode=current['files'][name][0] if name in current['files'] else (0o700 if git_mode & 0o111 else 0o600)
            os.chmod(worktree/name,mode)
        predicted=capture(worktree)
        # Compute expected parent status with a copy of its original index, never its live index.
        from .managed_workspace import temporary_root
        with tempfile.TemporaryDirectory(prefix='unicore-status-predict-',dir=temporary_root(self.root)) as temporary:
            index=Path(temporary)/'index';index.write_bytes(current['index'])
            status=git(self.root,'status','--porcelain=v1','-z','--untracked-files=all',index=index,worktree=worktree)
        state=dict(current['state']);state['files']=predicted['state']['files'];state['status_sha256']=hashlib.sha256(status).hexdigest()
        return {'fingerprint':digest(state),'files':predicted['files'],'state':state}

    def publish(self,current,predicted):
        # Intent is already durable. Per-file replace is atomic, the whole batch is not.
        # On interruption, partial effects remain uncertain and are never replayed.
        self.validate(current['fingerprint'])
        before=current['files'];after=predicted['files']
        if current.get('native') is not None:
            from . import darwin_publish
            from .darwin_metadata import bounded_reads
            try:
                common = Path(os.fsdecode(git(self.root, 'rev-parse', '--git-common-dir')).strip())
                common = (self.root / common).absolute()
                no_links(common)
                if common == self.root or (self.root in common.parents and common != self.root / '.git'):
                    raise SnapshotError('APFS staging requires private Git metadata outside project contents')
                with bounded_reads():
                    proofs = darwin_publish.publish(self.root, before, after, current['native'], common)
            except (OSError, ValueError, AttributeError) as exc:
                raise SnapshotError('APFS publication could not be verified; no automatic replay. ' + str(exc)) from None
            state = dict(predicted['state'])
            state['status_sha256'] = _status_evidence(state['status_sha256'], proofs)
            predicted['fingerprint'] = digest(state)
            return
        for name in sorted(set(before)|set(after)):
            if before.get(name)==after.get(name):continue
            safe_path(name);path=self.root/name;no_links(path)
            if name in before:
                if read_regular(path,MAX_BYTES)!= (before[name][1],before[name][0]):
                    raise SnapshotError('Parent changed before file publication')
            elif path.exists() or path.is_symlink():
                raise SnapshotError('New file destination changed before publication')
            if platform_compat.IS_WINDOWS:
                self._publish_windows(current,name,after);continue
            directory=os.open(self.root,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW)
            try:
                root_info=os.fstat(directory)
                if [root_info.st_dev,root_info.st_ino]!=current['state']['root_identity']:
                    raise SnapshotError('Parent root identity changed before publication')
                parts=name.split('/')
                for part in parts[:-1]:
                    try:os.mkdir(part,mode=0o700,dir_fd=directory)
                    except FileExistsError:pass
                    child=os.open(part,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW,dir_fd=directory)
                    os.close(directory);directory=child
                leaf=parts[-1]
                if name not in after:
                    os.unlink(leaf,dir_fd=directory);os.fsync(directory);continue
                mode,data=after[name]
                temporary='.unicore-publish-'+uuid.uuid4().hex
                fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW,0o600,dir_fd=directory)
                try:
                    with os.fdopen(fd,'wb') as stream:
                        stream.write(data);stream.flush();os.fchown(stream.fileno(),platform_compat.getuid(),platform_compat.getgid());platform_compat.fchmod(stream.fileno(),mode)
                        from .managed_workspace import scope_for
                        managed=scope_for(self.root)
                        if managed is None:require_plain_metadata(stream.fileno())
                        else:managed.validate()
                        os.fsync(stream.fileno())
                    os.replace(temporary,leaf,src_dir_fd=directory,dst_dir_fd=directory)
                    os.fsync(directory)
                finally:
                    try:os.unlink(temporary,dir_fd=directory)
                    except FileNotFoundError:pass
            finally:os.close(directory)

    def _publish_windows(self,current,name,after):
        """Windows: no directory descriptors, so the same steps by path; junctions/symlinks are refused before
        each step (a race between check and write is possible there, as documented in platform_compat)."""
        info=os.stat(self.root)
        if [info.st_dev,info.st_ino]!=current['state']['root_identity']:
            raise SnapshotError('Parent root identity changed before publication')
        _windows_plain_directory(self.root)
        parts=name.split('/');directory=self.root
        for part in parts[:-1]:
            directory=directory/part
            try:os.mkdir(directory)
            except FileExistsError:pass
            _windows_plain_directory(directory)
        leaf=directory/parts[-1]
        if name not in after:
            if platform_compat.is_link_like(leaf):raise SnapshotError('Publication target is redirected')
            os.unlink(leaf);return
        mode,data=after[name]
        temporary=directory/('.unicore-publish-'+uuid.uuid4().hex)
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_BINARY,0o600)
        try:
            with os.fdopen(fd,'wb') as stream:
                stream.write(data);stream.flush();os.fsync(stream.fileno())
            platform_compat.fchmod(-1,mode,path=str(temporary))
            from .managed_workspace import scope_for
            managed=scope_for(self.root)
            if managed is not None:managed.validate()
            if platform_compat.is_link_like(leaf):raise SnapshotError('Publication target is redirected')
            os.replace(temporary,leaf)
        finally:
            try:os.unlink(temporary)
            except FileNotFoundError:pass
