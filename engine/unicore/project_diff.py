"""Bounded INDEX-to-raw-file observation. No Git writes, prompt source or undo."""
from . import platform_compat
import asyncio,difflib,hashlib,json,os,re,selectors,signal,stat,struct,subprocess,sys,time,uuid,threading
from pathlib import Path
from .project_attachment import root_open,parts,safe_text
from .context_import import _system_alias
from .dialogue_export import _ancestor,_private,_initialize_created_file
from .private_directory import create_private_directory

ERROR='Diff недоступен или изменился. Просмотр не завершён; это не отсутствие изменений. Повторите явный просмотр.'
LIMITS={'index':16*1024*1024,'entries':2000,'copy':64*1024*1024,'files':8192,'scan':16384,'depth':16,'file':256*1024,'lines':4000,'output':128*1024,'paths':3*1024*1024,'stderr':65536,'copy_seconds':10,'git_seconds':5,'job_seconds':15}
class DiffError(ValueError):pass
_INTERRUPTED=False
def interrupt():
    global _INTERRUPTED
    _INTERRUPTED=True
def _check_interrupt():
    if _INTERRUPTED:_refuse()

def _sha(data):return hashlib.sha256(data).hexdigest()
def _id(st):return (st.st_dev,st.st_ino)
def _fp(st):return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_mode,st.st_nlink)
def _refuse():raise DiffError(ERROR)
def _regular(st,cap):
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size>cap:_refuse()
def _read(fd,name,cap,tick=lambda:None):
    before=os.stat(name,dir_fd=fd,follow_symlinks=False);_regular(before,cap)
    handle=os.open(name,os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK|platform_compat.O_CLOEXEC,dir_fd=fd)
    try:
        if _fp(before)!=_fp(os.fstat(handle)):_refuse()
        data=bytearray()
        while len(data)<=cap:
            tick();chunk=os.read(handle,min(65536,cap+1-len(data)))
            if not chunk:break
            data.extend(chunk)
        if len(data)>cap or len(data)!=before.st_size or _fp(before)!=_fp(os.fstat(handle)) or _fp(before)!=_fp(os.stat(name,dir_fd=fd,follow_symlinks=False)):_refuse()
        return bytes(data),_fp(before)
    finally:os.close(handle)

def _open_git(root):
    fd=root_open(root)
    try:
        git=os.open('.git',os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=fd)
        return fd,git
    except BaseException:os.close(fd);raise

def index_observation(root):
    fd,git=_open_git(root)
    try:
        data,fp=_read(git,'index',LIMITS['index'])
        if len(data)<32 or data[:4]!=b'DIRC':_refuse()
        version,count=struct.unpack('>II',data[4:12])
        if version!=2 or count>LIMITS['entries']:_refuse()
        if hashlib.sha1(data[:-20]).digest()!=data[-20:]:_refuse()
        return {'root_identity':list(_id(os.fstat(fd))),'git_identity':list(_id(os.fstat(git))),'index_fingerprint':list(fp),'index_digest':_sha(data)}
    finally:os.close(git);os.close(fd)

def _expected(root,value):
    current=index_observation(root)
    if type(value) is not dict or any(current[k]!=value.get(k) for k in current):_refuse()
    return current

def current_bytes(root,relative,root_identity):
    names=parts(relative);fd=root_open(root);opened=[];missing=False
    try:
        if list(_id(os.fstat(fd)))!=root_identity:_refuse()
        opened.append(((),_id(os.fstat(fd))))
        for i,name in enumerate(names[:-1]):
            try:new=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=fd)
            except FileNotFoundError:missing=True;break
            os.close(fd);fd=new;opened.append((names[:i+1],_id(os.fstat(fd))))
        if missing:data,fp=b'',None
        else:
            try:data,fp=_read(fd,names[-1],LIMITS['file'])
            except FileNotFoundError:data,fp=b'',None
        # Reopen the full namespace; a held old parent descriptor is not authority.
        check=root_open(root)
        try:
            if list(_id(os.fstat(check)))!=root_identity:_refuse()
            for i,name in enumerate(names[:-1]):
                try:new=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=check)
                except FileNotFoundError:
                    if not missing or i!=len(opened)-1:_refuse()
                    return b'',None
                os.close(check);check=new
                if i+1>=len(opened) or _id(os.fstat(check))!=opened[i+1][1]:_refuse()
            try:now=os.stat(names[-1],dir_fd=check,follow_symlinks=False)
            except FileNotFoundError:
                if fp is not None:_refuse()
            else:
                if fp is None or _fp(now)!=fp:_refuse()
        finally:os.close(check)
        return data,list(fp) if fp is not None else None
    finally:os.close(fd)

def recheck(root,result):
    _expected(root,result)
    if 'selection' in result:
        raw,fp=current_bytes(root,result['selection']['path'],result['root_identity'])
        if fp!=result.get('current_fingerprint') or _sha(raw)!=result.get('current_digest'):_refuse()
    return True

class Snapshot:
    def __init__(self,root,parent,objects=False):
        self.root=str(root);self.parent=Path(_system_alias(Path(parent)));self.objects=objects;self.fd=None;self.source=None;self.rootfd=None;self.parentfd=None
        self.created=[];self.directories={};self.count=0;self.bytes=0;self.scanned=0;self.deadline=time.monotonic()+LIMITS['copy_seconds'];self.path=self.parent/('diff-'+uuid.uuid4().hex)
    def tick(self):
        _check_interrupt()
        if time.monotonic()>self.deadline:_refuse()
    def _entries(self,fd):
        with os.scandir(fd) as rows:
            for entry in rows:
                self.tick();self.scanned+=1
                if self.scanned>LIMITS['scan']:_refuse()
                yield entry.name,entry.stat(follow_symlinks=False)
    def _dir(self,relative):
        if len(relative)>LIMITS['depth']:_refuse()
        fd=os.dup(self.fd)
        try:
            for i,name in enumerate(relative):
                key=tuple(relative[:i+1])
                if key not in self.directories:
                    create_private_directory(fd,name)
                nxt=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=fd)
                try:_private(nxt,True)
                except BaseException:os.close(nxt);raise
                observed=_id(os.fstat(nxt))
                if key in self.directories and self.directories[key]!=observed:os.close(nxt);_refuse()
                self.directories[key]=observed;os.close(fd);fd=nxt
            return fd
        except BaseException:os.close(fd);raise
    def _write(self,relative,data):
        self.tick()
        if self.count>=LIMITS['files'] or self.bytes+len(data)>LIMITS['copy']:_refuse()
        self.count+=1;self.bytes+=len(data)
        directory=self._dir(relative[:-1]);handle=None
        try:
            handle=os.open(relative[-1],os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,0o600,dir_fd=directory)
            # Register immediately after O_EXCL, before ACL init, fsync or plaintext.
            self.created.append((tuple(relative),_id(os.fstat(handle))))
            _initialize_created_file(handle);off=0
            while off<len(data):
                self.tick();n=os.write(handle,data[off:off+65536])
                if n<=0:_refuse()
                off+=n
            os.fsync(handle);_private(handle,False);self.tick()
        finally:
            if handle is not None:os.close(handle)
            os.close(directory)
    def _source_file(self,relative,cap):
        fd=os.dup(self.source);parents=[]
        try:
            for name in relative[:-1]:
                new=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=fd);os.close(fd);fd=new;parents.append(_id(os.fstat(fd)))
            data,fp=_read(fd,relative[-1],cap,self.tick)
            check=os.dup(self.source)
            try:
                for i,name in enumerate(relative[:-1]):
                    new=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=check);os.close(check);check=new
                    if _id(os.fstat(check))!=parents[i]:_refuse()
                if _fp(os.stat(relative[-1],dir_fd=check,follow_symlinks=False))!=fp:_refuse()
            finally:os.close(check)
            return data
        finally:os.close(fd)
    def _copy(self,relative,cap):
        if self.count>=LIMITS['files']:_refuse()
        data=self._source_file(relative,min(cap,LIMITS['copy']-self.bytes))
        self._write(relative,data);return data
    def __enter__(self):
        try:
            self.observation=index_observation(self.root);self.rootfd,self.source=_open_git(self.root)
            if list(_id(os.fstat(self.rootfd)))!=self.observation['root_identity'] or list(_id(os.fstat(self.source)))!=self.observation['git_identity']:_refuse()
            # Inspect only needed namespace, never follow or copy original config/refs.
            for name,st in self._entries(self.source):
                if not(stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)) or stat.S_ISREG(st.st_mode) and st.st_nlink!=1:_refuse()
                if name in ('commondir','gitdir') or name.startswith('sharedindex.'):_refuse()
            self.parentfd=_ancestor(self.parent);create_private_directory(self.parentfd,self.path.name)
            self.fd=os.open(self.path.name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=self.parentfd);_private(self.fd,True);self.directories[()]=_id(os.fstat(self.fd))
            copied_index=self._copy(('index',),LIMITS['index'])
            if _sha(copied_index)!=self.observation['index_digest']:_refuse()
            for rel in (('objects',),('objects','pack'),('refs',),('refs','heads')):
                fd=self._dir(rel);os.close(fd)
            obj=os.open('objects',os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=self.source)
            try:
                for name,st in self._entries(obj):
                    if not stat.S_ISDIR(st.st_mode):_refuse()
                    sub=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=obj)
                    try:
                        if re.fullmatch('[0-9a-f]{2}',name):
                            for leaf,info in self._entries(sub):
                                if not re.fullmatch('[0-9a-f]{38}',leaf):_refuse()
                                _regular(info,LIMITS['copy'])
                                if self.objects:self._copy(('objects',name,leaf),LIMITS['copy'])
                        elif name=='pack':
                            names=[]
                            for leaf,info in self._entries(sub):
                                if not re.fullmatch(r'pack-[0-9a-f]{40}\.(pack|idx)',leaf):_refuse()
                                _regular(info,LIMITS['copy']);names.append(leaf)
                            pool=set(names)
                            for leaf in names:
                                if leaf.rsplit('.',1)[0]+('.idx' if leaf.endswith('.pack') else '.pack') not in pool:_refuse()
                                if self.objects:self._copy(('objects','pack',leaf),LIMITS['copy'])
                        elif name=='info':
                            for leaf,info in self._entries(sub):
                                if leaf in ('alternates','http-alternates'):_refuse()
                                _regular(info,LIMITS['copy'])
                        else:_refuse()
                    finally:os.close(sub)
            finally:os.close(obj)
            self._write(('HEAD',),b'ref: refs/heads/unborn\n');self._write(('config',),b'[core]\n repositoryformatversion = 0\n bare = false\n filemode = true\n')
            _expected(self.root,self.observation);self.check();return self
        except BaseException:self.close();raise
    def check(self):
        self.tick();fd=root_open(self.path)
        try:
            if _id(os.fstat(fd))!=self.directories[()]:_refuse()
            _private(fd,True)
        finally:os.close(fd)
        _expected(self.root,self.observation)
    def close(self):
        if self.fd is not None:
            for relative,identity in reversed(self.created):
                fd=os.dup(self.fd)
                try:
                    for i,name in enumerate(relative[:-1]):
                        new=os.open(name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=fd);os.close(fd);fd=new
                        if _id(os.fstat(fd))!=self.directories[relative[:i+1]]:raise OSError()
                    st=os.stat(relative[-1],dir_fd=fd,follow_symlinks=False)
                    if _id(st)==identity and stat.S_ISREG(st.st_mode):os.unlink(relative[-1],dir_fd=fd)
                except OSError:pass
                finally:os.close(fd)
        for key in ('fd','source','rootfd','parentfd'):
            value=getattr(self,key,None)
            if value is not None:os.close(value);setattr(self,key,None)
    def __exit__(self,*exc):self.close()

def command(argv,cwd,env,input=b'',cap=1024*1024):
    p=subprocess.Popen(argv,cwd=cwd,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,close_fds=True)
    selector=selectors.DefaultSelector();out=bytearray();err=bytearray();deadline=time.monotonic()+LIMITS['git_seconds']
    try:
        selector.register(p.stdout,selectors.EVENT_READ,out);selector.register(p.stderr,selectors.EVENT_READ,err);written=0
        if input:os.set_blocking(p.stdin.fileno(),False);selector.register(p.stdin,selectors.EVENT_WRITE,None)
        else:p.stdin.close()
        while selector.get_map():
            _check_interrupt()
            if time.monotonic()>deadline:_refuse()
            for key,_ in selector.select(.05):
                if key.data is None:
                    written+=os.write(p.stdin.fileno(),input[written:written+4096])
                    if written==len(input):selector.unregister(p.stdin);p.stdin.close()
                else:
                    chunk=os.read(key.fileobj.fileno(),65536)
                    if not chunk:selector.unregister(key.fileobj)
                    else:key.data.extend(chunk)
                    if len(out)>cap or len(err)>LIMITS['stderr']:_refuse()
        if p.wait(timeout=1)!=0:_refuse()
        return bytes(out)
    finally:
        selector.close()
        if p.poll() is None:p.kill();p.wait()
        for f in (p.stdin,p.stdout,p.stderr):f.close()

def _git(snapshot,*args,input=b'',cap=1024*1024):
    from .managed_workspace import trusted_git
    snapshot.check();git=trusted_git()
    env={'HOME':str(snapshot.path),'XDG_CONFIG_HOME':str(snapshot.path),'TMPDIR':str(snapshot.path),'LC_ALL':'C','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':os.devnull,'GIT_ATTR_NOSYSTEM':'1','GIT_OPTIONAL_LOCKS':'0','GIT_TERMINAL_PROMPT':'0','GIT_NO_LAZY_FETCH':'1'}
    prefix=[git,'--no-pager','--no-replace-objects','--git-dir='+str(snapshot.path),'-c','core.fsmonitor=false','-c','core.hooksPath='+os.devnull,'-c','core.attributesFile='+os.devnull]
    return command(prefix+list(args),snapshot.path,env,input,cap)

def parse_catalog(raw):
    if len(raw)>LIMITS['paths'] or not raw.endswith(b'\0') and raw:_refuse()
    rows=[];omitted=0;seen=set()
    for record in raw.split(b'\0')[:-1]:
        if len(rows)+omitted>=LIMITS['entries']:_refuse()
        try:meta,path=record.split(b'\t',1);mode,oid,stage=meta.split(b' ');name=path.decode('utf-8')
        except (ValueError,UnicodeError):_refuse()
        if mode not in (b'100644',b'100755') or stage!=b'0' or not re.fullmatch(b'[0-9a-f]{40}',oid) or oid==b'0'*40:_refuse()
        if name in seen or not name or name.startswith('/') or any(v in ('','.','..') for v in name.split('/')):_refuse()
        seen.add(name)
        try:parts(name)
        except (ValueError,UnicodeError):omitted+=1;continue
        rows.append({'path':name,'oid':oid.decode('ascii'),'mode':mode.decode('ascii')})
    return rows,omitted

def _lines(raw):
    if len(raw)>LIMITS['file']:_refuse()
    text=raw.decode('utf-8')
    # CR is represented visibly, not normalized: raw CRLF differs from LF.
    if not safe_text(text.replace('\r','')):_refuse()
    pieces=text.split('\n');count=len(pieces)-(1 if pieces[-1]=='' else 0)
    if count>LIMITS['lines']:_refuse()
    result=[]
    for i,value in enumerate(pieces):
        if i==len(pieces)-1 and value=='':break
        escaped=value.replace('\\','\\\\').replace('\t','\\t').replace('\r','\\r')
        result.append(escaped+('\n' if i<len(pieces)-1 else ''))
    return result

def render_diff(before,after,path):
    left,right=_lines(before),_lines(after);chunks=[];size=0
    for line in difflib.unified_diff(left,right,fromfile='INDEX/'+path,tofile='DISK/'+path,n=3):
        if not line.endswith('\n'):line+='\n\\ No newline at end of file\n'
        size+=len(line.encode('utf-8'))
        if size>LIMITS['output']:_refuse()
        chunks.append(line)
    return ''.join(chunks)

def execute(request):
    if type(request) is not dict or set(request)-{'root','scratch_parent','selection','expected'}:_refuse()
    root=request.get('root');parent=request.get('scratch_parent')
    if type(root) is not str or type(parent) is not str or not Path(root).is_absolute() or not Path(parent).is_absolute():_refuse()
    from .managed_workspace import trusted_git
    trusted_git() # Unsupported executable refuses before sensitive copy.
    selection=request.get('selection');expected=request.get('expected')
    if selection is not None:
        if type(selection) is not dict or set(selection)!={'path','oid','mode'}:_refuse()
        parts(selection['path']);_expected(root,expected)
    with Snapshot(root,parent,objects=selection is not None) as snapshot:
        if expected is not None:_expected(root,expected)
        rows,omitted=parse_catalog(_git(snapshot,'ls-files','--stage','-z',cap=LIMITS['paths']))
        result=dict(snapshot.observation,rows=rows,omitted=omitted)
        if selection is not None:
            if selection not in rows:_refuse()
            oid=selection['oid'].encode('ascii');meta=_git(snapshot,'cat-file','--batch-check',input=oid+b'\n',cap=128)
            fields=meta.strip().split(b' ')
            if len(fields)!=3 or fields[0]!=oid or fields[1]!=b'blob' or not fields[2].isdigit():_refuse()
            length=int(fields[2])
            if length>LIMITS['file']:_refuse()
            raw=_git(snapshot,'cat-file','--batch',input=oid+b'\n',cap=length+128);header,sep,payload=raw.partition(b'\n')
            if not sep or header!=oid+b' blob '+str(length).encode() or len(payload)!=length+1 or payload[-1:]!=b'\n':_refuse()
            before=payload[:-1]
            if hashlib.sha1(b'blob '+str(length).encode()+b'\0'+before).hexdigest()!=selection['oid']:_refuse()
            after,current=current_bytes(root,selection['path'],result['root_identity'])
            text=render_diff(before,after,selection['path'])
            result.update(selection=selection,text=text,changed=before!=after,current_fingerprint=current,current_digest=_sha(after))
        snapshot.check();recheck(root,result);return result

def _controller(raw,cancel):
    # No asyncio watcher/poll: keep the session leader waitable until group cleanup.
    # WNOWAIT pins its PID/PGID even after exit; only the final wait reaps it.
    if not all(hasattr(os,n) for n in ('waitid','WNOWAIT','WEXITED','WNOHANG')):_refuse()
    deadline=time.monotonic()+LIMITS['job_seconds'];process=None;selector=selectors.DefaultSelector()
    out=bytearray();err=bytearray();written=0;completed=False
    def exited():
        return os.waitid(os.P_PID,process.pid,os.WEXITED|os.WNOHANG|os.WNOWAIT)
    try:
        if cancel.is_set():_refuse()
        worker=Path(__file__).with_name('project_diff_worker.py')
        process=subprocess.Popen([sys.executable,'-I','-S','-B',str(worker)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env={'LC_ALL':'C'},start_new_session=True,close_fds=True)
        # A cancellation during Popen is observed only after we own the returned handle.
        for stream in (process.stdin,process.stdout,process.stderr):os.set_blocking(stream.fileno(),False)
        selector.register(process.stdin,selectors.EVENT_WRITE,None)
        selector.register(process.stdout,selectors.EVENT_READ,out);selector.register(process.stderr,selectors.EVENT_READ,err)
        while selector.get_map():
            if cancel.is_set() or time.monotonic()>deadline:_refuse()
            for key,_ in selector.select(.02):
                try:
                    if key.data is None:
                        written+=os.write(process.stdin.fileno(),raw[written:written+4096])
                        if written==len(raw):selector.unregister(process.stdin);process.stdin.close()
                    else:
                        data=os.read(key.fileobj.fileno(),65536)
                        if not data:selector.unregister(key.fileobj)
                        else:key.data.extend(data)
                        if len(out)>LIMITS['paths']+LIMITS['output']+65536 or len(err)>LIMITS['stderr']:_refuse()
                except BlockingIOError:continue
            # Descendants holding pipes after leader exit must not extend the job forever.
            if exited() is not None and selector.get_map():
                # Drain remaining available pipe bytes on next iteration; deadline remains active.
                if cancel.is_set():_refuse()
        while exited() is None:
            if cancel.is_set() or time.monotonic()>deadline:_refuse()
            time.sleep(.01)
        status=exited()
        if status.si_code!=os.CLD_EXITED or status.si_status!=0 or err:_refuse()
        result=json.loads(out.decode('utf-8'))
        if type(result) is not dict or result.get('ok') is not True or type(result.get('result')) is not dict:_refuse()
        if cancel.is_set() or time.monotonic()>deadline:_refuse()
        # EOF + exit0 + full valid response means our worker completed execute,
        # including its Snapshot exits and direct Git waits. Not a sandbox proof.
        completed=True
        return result['result']
    finally:
        selector.close()
        if process is not None:
            cleanup_failed=False
            try:
                if not completed or cancel.is_set():
                    # PID/PGID remains pinned until the final wait. EPERM is NOT
                    # evidence of an empty group (Darwin zombie-only groups do this).
                    exited()
                    try:os.killpg(process.pid,signal.SIGTERM)
                    except ProcessLookupError:pass
                    except OSError:cleanup_failed=True
                    grace=time.monotonic()+2
                    while exited() is None and time.monotonic()<grace:time.sleep(.01)
                    try:os.killpg(process.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    except OSError:cleanup_failed=True
            finally:
                try:
                    # Even a group signal failure must not skip our direct child.
                    # Direct fallback cannot prove any remaining descendants exited.
                    if exited() is None:
                        try:os.kill(process.pid,signal.SIGKILL)
                        except ProcessLookupError:pass
                        except OSError:cleanup_failed=True
                    process.wait() # sole reap; no later PID/group signal
                finally:
                    for stream in (process.stdin,process.stdout,process.stderr):
                        if stream is not None:stream.close()
            if cleanup_failed:_refuse()

async def run_job(root,scratch_parent,*,selection=None,expected=None):
    request={'root':str(root),'scratch_parent':str(scratch_parent),'selection':selection,'expected':expected}
    if expected is not None:request['expected']={k:expected[k] for k in ('root_identity','git_identity','index_fingerprint','index_digest')}
    raw=json.dumps(request,ensure_ascii=False).encode('utf-8')
    if len(raw)>65536:_refuse()
    cancel=threading.Event();task=asyncio.create_task(asyncio.to_thread(_controller,raw,cancel));cancelled=False
    # wait() never cancels its input Task when this waiter is cancelled and
    # creates no shield wrapper reporting a concurrent failure on Python 3.14.
    while not task.done():
        try:await asyncio.wait({task})
        except asyncio.CancelledError:
            cancel.set();cancelled=True
    try:
        result=task.result() # exactly one retrieval, including cleanup failures
    except BaseException:
        if cancelled:raise asyncio.CancelledError() from None
        raise DiffError(ERROR) from None
    if cancelled:raise asyncio.CancelledError()
    return result
