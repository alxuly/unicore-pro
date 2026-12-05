"""Caller-owned bounded checks. Observed execution evidence, not a sandbox or proof."""
from dataclasses import dataclass
import hashlib
import errno
import codecs
import io
import tokenize
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import time
import unicodedata

from . import platform_compat

_MODULE_SOURCE = Path(__file__).read_bytes()
MAX_CHECK = 16384
MAX_OUTPUT = 65536

class VerificationError(ValueError):
    pass

@dataclass(frozen=True)
class VerificationSpec:
    label: str
    source: bytes
    timeout_seconds: int = 30

    def __post_init__(self):
        if (not isinstance(self.label,str) or not self.label or len(self.label)>128 or
                any(unicodedata.category(c).startswith('C') for c in self.label)):
            raise VerificationError('Invalid verification label')
        if type(self.source) is not bytes or not 0<len(self.source)<=MAX_CHECK:
            raise VerificationError('Verification source must be bounded immutable bytes')
        try:
            # Approval displays UTF-8 text; Python byte compilation must consume
            # exactly that encoding, not reinterpret an alternate coding cookie.
            if self.source.startswith(codecs.BOM_UTF8):
                raise ValueError('BOM is not supported in caller checks')
            encoding,_=tokenize.detect_encoding(io.BytesIO(self.source).readline)
            if codecs.lookup(encoding).name!='utf-8':
                raise ValueError('Non-UTF-8 Python coding cookie')
            text=self.source.decode('utf-8')
            if any((ord(c)<32 and c not in '\n\r\t') or ord(c)==127 or 0x202a<=ord(c)<=0x202e or 0x2066<=ord(c)<=0x2069 for c in text):
                raise ValueError('unsafe presentation controls')
            compile(self.source,'<caller-check>','exec')
        except (UnicodeError,SyntaxError,ValueError,LookupError):
            raise VerificationError('Verification requires UTF-8 Python source without a BOM or alternate encoding cookie') from None
        if type(self.timeout_seconds) is not int or not 1<=self.timeout_seconds<=60:
            raise VerificationError('Verification timeout must be 1..60 seconds')

    @property
    def sha256(self):
        return hashlib.sha256(self.source).hexdigest()

    def identity(self):
        return {'schema_version':1,'label':self.label,'check_sha256':self.sha256,
                'timeout_seconds':self.timeout_seconds,'runtime_sha256':runtime_identity()}


def load_verification_spec(path):
    from .working_snapshot import _read_regular,SnapshotError
    path=Path(path).absolute()
    try:data,_=_read_regular(path,MAX_CHECK,metadata=False)
    except SnapshotError:
        raise VerificationError('Verification file must be a bounded nonlinked regular file') from None
    return VerificationSpec(path.name,data)


def _assert_runtime():
    for name,(original,code) in _PINNED_FUNCTIONS.items():
        current=globals().get(name)
        if current is not original or current.__code__ is not code:
            raise VerificationError('Verification implementation callable changed')
    for owner,name,original,code in _PINNED_DEPENDENCIES:
        current=getattr(owner,name,None)
        if current is not original or (code is not None and getattr(current,'__code__',None) is not code):
            raise VerificationError('Verification process implementation changed')


def runtime_identity(_validate=_assert_runtime):
    _validate()
    if Path(__file__).read_bytes()!=_MODULE_SOURCE:
        raise VerificationError('Verification implementation changed after import')
    path=Path(sys.executable).resolve()
    info=path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size>128*1024*1024:
        raise VerificationError('Verification interpreter is unavailable')
    data=path.read_bytes()
    after=path.stat()
    if (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
        raise VerificationError('Verification interpreter changed')
    return hashlib.sha256(data+sys.version.encode()+_MODULE_SOURCE).hexdigest()


def capture_child(root):
    # Content-only read: no original metadata is copied or modified. Reuse bounded
    # Git/index/filter/private-path checks, not a second weaker path enumerator.
    from .working_snapshot import _capture,_read_regular
    return _capture(root,lambda path,limit:_read_regular(path,limit,metadata=False))


def write_private(path,data):
    from .working_snapshot import no_links
    no_links(Path(path).parent)
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,'O_NOFOLLOW',0),0o600)
    with os.fdopen(fd,'wb') as stream:
        stream.write(data);stream.flush();os.fsync(stream.fileno())


def prepare(directory,snapshot,spec):
    directory.mkdir(mode=0o700)
    candidate=directory/'candidate';candidate.mkdir(mode=0o700)
    for name,(mode,data) in snapshot['files'].items():
        path=candidate/name
        path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        write_private(path,data)
        os.chmod(path,0o700 if mode&0o111 else 0o600)
    check=directory/'check.py';write_private(check,spec.source)
    for name in ('home','tmp'):(directory/name).mkdir(mode=0o700)
    return check,candidate


def candidate_digest(root):
    from .working_snapshot import safe_path,_read_regular,MAX_FILES,MAX_BYTES,digest,no_links
    no_links(root)
    result={};total=0;pending=[root];count=0
    while pending:
        directory=pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                count+=1
                if count>MAX_FILES*2:raise VerificationError('Verification candidate exceeds bounds')
                path=Path(entry.path);name=path.relative_to(root).as_posix();safe_path(name)
                mode=entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):pending.append(path)
                elif stat.S_ISREG(mode):
                    data,permissions=_read_regular(path,MAX_BYTES-total,metadata=False);total+=len(data)
                    result[name]=[permissions,hashlib.sha256(data).hexdigest()]
                else:raise VerificationError('Verification candidate contains unsupported entries')
    return digest(result)


def execute(check,candidate,spec,cancel_event):
    """No inherited credentials; bounded output/time; only our own process group."""
    if platform_compat.IS_WINDOWS:
        return _execute_windows(check,candidate,spec,cancel_event)
    environment={'PATH':'/usr/bin:/bin','HOME':str(check.parent/'home'),
                 'TMPDIR':str(check.parent/'tmp'),'TMP':str(check.parent/'tmp'),
                 'TEMP':str(check.parent/'tmp'),'PYTHONDONTWRITEBYTECODE':'1',
                 'PYTHONNOUSERSITE':'1','LANG':'C.UTF-8'}
    command=[str(Path(sys.executable).resolve()),'-I','-B',str(check),str(candidate)]
    output=bytearray();reason=None;observed_exit=False;deferred_group_error=False
    process=subprocess.Popen(command,cwd=candidate,env=environment,stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
    deadline=time.monotonic()+spec.timeout_seconds
    selector=selectors.DefaultSelector();selector.register(process.stdout,selectors.EVENT_READ)
    try:
        while selector.get_map():
            if cancel_event.is_set():reason='cancelled';break
            if time.monotonic()>=deadline:reason='timeout';break
            for key,_ in selector.select(.05):
                chunk=os.read(key.fd,8192)
                if not chunk:selector.unregister(key.fileobj);continue
                output.extend(chunk)
                if len(output)>MAX_OUTPUT:reason='output_limit';break
            if reason:break
        # Retain the unreaped leader PID while signalling our process group.
        # No signal is sent after wait/reap, when that numeric ID could be reused.
        if reason is None and all(hasattr(os,name) for name in ('waitid','WNOWAIT','WEXITED','WNOHANG','P_PID')):
            while True:
                exited=os.waitid(os.P_PID,process.pid,os.WEXITED|os.WNOWAIT|os.WNOHANG)
                if exited is not None:
                    if (exited.si_pid!=process.pid or exited.si_code not in
                            (os.CLD_EXITED,os.CLD_KILLED,os.CLD_DUMPED)):
                        raise VerificationError('Verification child exit observation is invalid')
                    observed_exit=True
                    break
                if cancel_event.is_set():reason='cancelled';break
                if time.monotonic()>=deadline:reason='timeout';break
                time.sleep(.01)
        try:os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        except PermissionError as error:
            # Darwin filters zombies when signalling a process group, so an
            # unreaped zombie-only group can produce EPERM. This is NOT evidence
            # of absence. Defer only after our exact child's WNOWAIT exit record,
            # reap that child, then require ESRCH from the nonmutating probe below.
            if error.errno!=errno.EPERM or sys.platform!='darwin' or not observed_exit or reason is not None:
                raise
            deferred_group_error=True
        returncode=process.wait(timeout=2)
        if reason is None:
            try:os.killpg(process.pid,0)
            except ProcessLookupError:pass
            else:
                if deferred_group_error:
                    raise VerificationError('Verification group remains after deferred signal denial')
                reason='owned_group_not_quiescent'
    finally:
        selector.close();process.stdout.close()
        if process.poll() is None:
            try:os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            process.wait(timeout=2)
    evidence=check.parent/'output.txt'
    write_private(evidence,bytes(output[:MAX_OUTPUT]))
    return {'output_artifact':str(evidence),'output_artifact_sha256':hashlib.sha256(output[:MAX_OUTPUT]).hexdigest(),
            'exit_code':returncode,'execution_status':reason or ('passed' if returncode==0 else 'failed'),
            'output_sha256':hashlib.sha256(output).hexdigest(),'output_bytes':len(output),
            'output_truncated':len(output)>MAX_OUTPUT}

def _execute_windows(check,candidate,spec,cancel_event):
    """Windows: the same bounds without process groups or selectors on pipes. The checker runs in a kill-on-close
    Job object (platform_compat.start_group); the whole tree is stopped at the end, as killpg does on POSIX.
    Output is read by a thread (select() takes only sockets on Windows)."""
    import threading
    environment=platform_compat.child_environment()
    home=str(check.parent/'home');tmp=str(check.parent/'tmp')
    environment.update({'HOME':home,'USERPROFILE':home,'TMP':tmp,'TEMP':tmp,'PYTHONDONTWRITEBYTECODE':'1',
                        'PYTHONNOUSERSITE':'1','PYTHONUTF8':'1'})
    command=[str(Path(sys.executable).resolve()),'-I','-B',str(check),str(candidate)]
    output=bytearray();finished=threading.Event();reason=None
    process=platform_compat.start_group(command,cwd=candidate,env=environment,stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    def pump():
        try:
            while len(output)<=MAX_OUTPUT:
                chunk=process.stdout.read1(8192) if hasattr(process.stdout,'read1') else process.stdout.read(8192)
                if not chunk:break
                output.extend(chunk)
        except (OSError,ValueError):
            pass
        finally:
            finished.set()
    reader=threading.Thread(target=pump,name='unicore-verify-output',daemon=True);reader.start()
    deadline=time.monotonic()+spec.timeout_seconds
    try:
        while True:
            if cancel_event.is_set():reason='cancelled';break
            if time.monotonic()>=deadline:reason='timeout';break
            if len(output)>MAX_OUTPUT:reason='output_limit';break
            if process.poll() is not None:
                # The leader exited; a descendant still holding the pipe means the tree is not quiescent.
                if not finished.wait(2):reason='owned_group_not_quiescent'
                break
            time.sleep(.02)
    finally:
        platform_compat.stop_group_windows(process,timeout=5)
        reader.join(2)
        try:process.stdout.close()
        except OSError:pass
    returncode=process.returncode
    evidence=check.parent/'output.txt'
    write_private(evidence,bytes(output[:MAX_OUTPUT]))
    return {'output_artifact':str(evidence),'output_artifact_sha256':hashlib.sha256(output[:MAX_OUTPUT]).hexdigest(),
            'exit_code':returncode,'execution_status':reason or ('passed' if returncode==0 else 'failed'),
            'output_sha256':hashlib.sha256(output).hexdigest(),'output_bytes':len(output),
            'output_truncated':len(output)>MAX_OUTPUT}

# Pin live callables as well as file bytes. These detect supported observer/approval
# substitutions, not arbitrary hostile Python code or OS-level interference.
_PINNED_FUNCTIONS={name:(value,value.__code__) for name,value in list(globals().items())
                   if callable(value) and getattr(value,'__module__',None)==__name__
                   and hasattr(value,'__code__')}
_PINNED_DEPENDENCIES=[]
for _owner,_names in ((subprocess,('Popen',)),(os,('killpg','read','open','fstat','fdopen','fsync')),
                     (selectors,('DefaultSelector',)),(VerificationSpec,('identity','__post_init__'))):
    for _name in _names:
        _value=getattr(_owner,_name,None)   # os.killpg does not exist on Windows
        _PINNED_DEPENDENCIES.append((_owner,_name,_value,getattr(_value,'__code__',None)))

for _owner in (subprocess.Popen,selectors.DefaultSelector):
    for _name,_value in vars(_owner).items():
        if hasattr(_value,'__code__'):
            _PINNED_DEPENDENCIES.append((_owner,_name,_value,_value.__code__))
if hasattr(os,'waitid'):
    _PINNED_DEPENDENCIES.append((os,'waitid',os.waitid,None))
