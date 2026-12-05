"""Host-only selected-file working copy. Never an in-place apply or MCP tool.

Trusted host/private output namespace required. No atomic source snapshot/CAS,
no rollback, no executable-bit preservation, no approval replay after restart.
Partial artifacts are retained; their path is a locator, never delete authority.
"""
from dataclasses import dataclass
import hashlib
import difflib
import json
import os
from pathlib import Path
import stat
import threading
import time
import uuid
from unicore.native_project_staging import Snapshot, Entry, Limits, DIR, _absolute_dir, _selection, _read, _outside_source

class CopyError(ValueError):
    def __init__(self,reason,retained_locator=None):
        super().__init__(reason)
        self.retained_locator=retained_locator
        self.locator_is_ownership=False

def _hash(b):return hashlib.sha256(b).hexdigest()
def _json(x):return json.dumps(x,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode()
def _identity(fd):
    s=os.fstat(fd);return s.st_dev,s.st_ino

def _private_dir(fd):
    s=os.fstat(fd)
    if s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)!=0o700:raise CopyError('directory mode or owner changed')

def _parent(path,source_identity,expected=None):
    fd=_absolute_dir(path)
    try:
        s=os.fstat(fd)
        if s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)!=0o700:raise CopyError('private owned 0700 parent required')
        if expected is not None and _identity(fd)!=expected:raise CopyError('parent identity changed')
        _outside_source(fd,source_identity)
        return fd
    except BaseException:os.close(fd);raise

@dataclass(frozen=True)
class _Plan:
    source: str
    parent: str
    snapshot: Snapshot
    parent_identity: tuple
    files: tuple
    plan_id: str
    bundle_name: str
    digest: str
    metadata: bytes
    preview: str
    preview_truncated: bool

def _prepare(source,snapshot,files,parent):
    if type(snapshot) is not Snapshot or type(snapshot.entries) is not tuple or not snapshot.entries:raise CopyError('trusted Snapshot required')
    limits=Limits()
    if type(snapshot.root_identity) is not tuple or len(snapshot.root_identity)!=2 or any(type(v) is not int for v in snapshot.root_identity):raise CopyError('invalid source identity')
    if any(type(e) is not Entry or type(e.path) is not str or type(e.sha256) is not str or type(e.size) is not int for e in snapshot.entries):raise CopyError('invalid snapshot')
    if any(not 0<=e.size<=limits.per_file for e in snapshot.entries) or sum(e.size for e in snapshot.entries)>limits.total:raise CopyError('source total limit')
    paths=_selection(tuple(e.path for e in snapshot.entries),limits)
    if type(files) is not dict or set(files)!=set(paths):raise CopyError('exact selected-file mirror required')
    for p in paths:
        if any(q.casefold().startswith(p.casefold()+'/') for q in paths):raise CopyError('ancestor collision')
    values=tuple((p,files[p]) for p in sorted(paths))
    if any(type(b) is not bytes or len(b)>limits.per_file for _,b in values) or sum(len(b) for _,b in values)>limits.total:raise CopyError('bounded immutable bytes required')
    source=os.fspath(source);parent=os.fspath(parent)
    originals={}
    sfd=_absolute_dir(source)
    try:
        if _identity(sfd)!=snapshot.root_identity:raise CopyError('source root changed')
        for e in snapshot.entries:
            actual,original=_read(sfd,e.path,limits)
            if actual!=e:raise CopyError('source preimage conflict')
            originals[e.path]=original
    finally:os.close(sfd)
    pfd=_parent(parent,snapshot.root_identity)
    try:pid=_identity(pfd)
    finally:os.close(pfd)
    ident=str(uuid.uuid4());name='selected-copy-'+uuid.uuid4().hex
    selected=[dict(path=p,before_sha256=next(e.sha256 for e in snapshot.entries if e.path==p),after_sha256=_hash(b),size=len(b)) for p,b in values]
    meta=dict(version=1,action='create-selected-file-working-copy',scope='selected-files-only-original-unchanged',plan_id=ident,bundle_name=name,source_identity=list(snapshot.root_identity),parent_identity=list(pid),selected=selected,layout='files/')
    encoded=_json(meta)
    preview=[];remaining=6000;truncated=False
    for path,data in values:
        if originals[path]==data:continue
        truncated=truncated or len(originals[path])>4096 or len(data)>4096
        before=originals[path][:4096].decode('utf-8',errors='replace').splitlines(keepends=True)
        after=data[:4096].decode('utf-8',errors='replace').splitlines(keepends=True)
        for line in difflib.unified_diff(before,after,fromfile='before/'+path,tofile='after/'+path,n=2):
            escaped=json.dumps(line,ensure_ascii=True)[1:-1]+'\n'
            if len(escaped)>remaining:
                preview.append(escaped[:remaining]);truncated=True;remaining=0;break
            preview.append(escaped);remaining-=len(escaped)
        if remaining==0:break
    return _Plan(source,parent,snapshot,pid,values,ident,name,_hash(encoded),encoded,''.join(preview),truncated)

class WorkingCopyRequest:
    def __init__(self,source_root,snapshot,verified_files,private_parent):
        try:self.__plan=_prepare(source_root,snapshot,verified_files,private_parent)
        except (OSError,ValueError) as e:raise CopyError('invalid working-copy plan') from e
        self.__lock=threading.Lock();self.__closed=False;self.__decision=False;self.__approved=False;self.__used=False;self.__deadline=None;self.__bundle_identity=None
    def describe(self):
        p=self.__plan;m=json.loads(p.metadata)
        return {k:m[k] for k in ('action','scope','plan_id','bundle_name','selected')}|dict(digest=p.digest,destination_parent=p.parent,approval_timeout_seconds=60,review_diff=p.preview,review_diff_truncated=p.preview_truncated)
    def producer_closed(self,verified):
        with self.__lock:
            if self.__decision or self.__used or self.__deadline is not None:raise CopyError('cleanup attestation already finalized')
            self.__closed=verified is True
            self.__deadline=time.monotonic()+60
    def confirm(self,plan_id,digest,allow):
        with self.__lock:
            if self.__decision or self.__used:return False
            self.__decision=True;p=self.__plan
            self.__approved=(self.__closed and self.__deadline is not None and time.monotonic()<self.__deadline and type(allow) is bool and allow and plan_id==p.plan_id and digest==p.digest)
            return bool(self.__approved)
    def publish(self,cancel):
        with self.__lock:
            if self.__used:raise CopyError('publication consumed; no replay')
            self.__used=True
            if not self.__approved or self.__deadline is None or time.monotonic()>=self.__deadline or cancel.is_set():raise CopyError('publication not authorized')
        return _publish(self.__plan,cancel,self.__record_bundle)
    def __record_bundle(self,identity):
        with self.__lock:self.__bundle_identity=identity
    def recover(self):
        with self.__lock:identity=self.__bundle_identity
        if identity is None:raise CopyError('no known created bundle identity')
        return _recover(self.__plan,identity)

def _check_source(p):
    fd=_absolute_dir(p.source)
    try:
        if _identity(fd)!=p.snapshot.root_identity:raise CopyError('source root changed')
        for e in p.snapshot.entries:
            if _read(fd,e.path,Limits())[0]!=e:raise CopyError('source preimage conflict')
    finally:os.close(fd)

def _write(fd,name,data):
    f=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600,dir_fd=fd)
    try:
        view=memoryview(data)
        while view:
            n=os.write(f,view)
            if n<=0:raise CopyError('write failed')
            view=view[n:]
        os.fsync(f)
    finally:os.close(f)
    os.fsync(fd)

def _mkdir(fd,name):
    os.mkdir(name,0o700,dir_fd=fd);os.fsync(fd)
    new=os.open(name,DIR,dir_fd=fd)
    try:os.fsync(new);return new
    except BaseException:os.close(new);raise

def _publish(p,cancel,record_bundle):
    parent=None;root=None;files=None;created=False
    def check():
        if cancel.is_set():raise CopyError('cancelled before commit')
    try:
        check();_check_source(p);parent=_parent(p.parent,p.snapshot.root_identity,p.parent_identity);check()
        os.mkdir(p.bundle_name,0o700,dir_fd=parent);created=True
        root=os.open(p.bundle_name,DIR,dir_fd=parent);rid=_identity(root);record_bundle(rid)
        os.fsync(parent);os.fsync(root)
        files=_mkdir(root,'files')
        for path,data in p.files:
            check();fd=os.dup(files)
            try:
                for part in path.split('/')[:-1]:
                    try:new=_mkdir(fd,part)
                    except FileExistsError:new=os.open(part,DIR,dir_fd=fd)
                    os.close(fd);fd=new
                _write(fd,path.split('/')[-1],data)
            finally:os.close(fd)
        check();_verify_files(files,p)
        current=_parent(p.parent,p.snapshot.root_identity,p.parent_identity)
        try:
            c=os.open(p.bundle_name,DIR,dir_fd=current)
            try:
                if _identity(c)!=rid:raise CopyError('bundle identity changed')
            finally:os.close(c)
        finally:os.close(current)
        check()
        marker=_json(dict(version=1,digest=p.digest,plan=json.loads(p.metadata)))
        _write(root,'COMMITTED.json',marker)
        if _read(root,'COMMITTED.json',Limits())[1]!=marker:raise CopyError('commit readback mismatch')
        os.fsync(root);os.fsync(parent)
        _private_dir(root);_private_dir(files)
        # Commit is the point of no return. A concurrent late cancellation does
        # not roll back or falsely describe a durably committed copy as absent.
        return dict(status='committed-selected-file-copy',path=str(Path(p.parent)/p.bundle_name),digest=p.digest,original_unchanged=True,selected_files=len(p.files),cancelled_after_commit=cancel.is_set())
    except (OSError,ValueError) as e:
        raise CopyError('copy not confirmed; retained artifact is not replayable',str(Path(p.parent)/p.bundle_name) if created else None) from e
    finally:
        for fd in (files,root,parent):
            if fd is not None:os.close(fd)

def _verify_files(fd,p):
    _private_dir(fd)
    expected={path:data for path,data in p.files};seen=set()
    def walk(d,prefix=''):
        entries=os.listdir(d)
        if len(entries)>Limits().count*Limits().depth:raise CopyError('entry limit')
        for name in entries:
            path=prefix+name;s=os.stat(name,dir_fd=d,follow_symlinks=False)
            if stat.S_ISDIR(s.st_mode):
                if s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)!=0o700 or not any(x.startswith(path+'/') for x in expected):raise CopyError('unexpected directory')
                child=os.open(name,DIR,dir_fd=d)
                try:walk(child,path+'/')
                finally:os.close(child)
            elif path in expected:
                entry,data=_read(fd,path,Limits())
                if data!=expected[path] or s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)!=0o600:raise CopyError('copy content mismatch')
                seen.add(path)
            else:raise CopyError('unexpected file')
    walk(fd)
    if seen!=set(expected):raise CopyError('incomplete selected-file copy')

def _recover(p,identity):
    parent=_parent(p.parent,p.snapshot.root_identity,p.parent_identity);root=None;files=None
    try:
        root=os.open(p.bundle_name,DIR,dir_fd=parent)
        if _identity(root)!=identity:raise CopyError('bundle replaced')
        _private_dir(root)
        if set(os.listdir(root))!={'files','COMMITTED.json'}:raise CopyError('incomplete or unexpected bundle')
        marker_stat=os.stat('COMMITTED.json',dir_fd=root,follow_symlinks=False)
        if marker_stat.st_uid!=os.getuid() or stat.S_IMODE(marker_stat.st_mode)!=0o600:raise CopyError('commit privacy changed')
        entry,data=_read(root,'COMMITTED.json',Limits())
        expected=_json(dict(version=1,digest=p.digest,plan=json.loads(p.metadata)))
        if data!=expected:raise CopyError('commit mismatch')
        files=os.open('files',DIR,dir_fd=root);_verify_files(files,p)
        return dict(status='observed-complete-selected-file-copy',digest=p.digest,path=str(Path(p.parent)/p.bundle_name),read_only=True,durability_verified=False)
    except (OSError,ValueError) as e:raise CopyError('recovery did not verify committed copy') from e
    finally:
        for fd in (files,root,parent):
            if fd is not None:os.close(fd)

def recover_copy(request):
    if type(request) is not WorkingCopyRequest:raise CopyError('trusted in-memory request required; no serialized approval replay')
    return request.recover()
