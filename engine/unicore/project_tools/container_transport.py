"""Experimental selected-project container transport; no model or auth API.

A trusted daemon/image/host and private state directory are assumed. Each object
is single-use, no write replay, durable create intent/CID precedes start.
"""
import base64, hashlib, json, os, re, selectors, stat, subprocess, sys, threading, time, uuid
from pathlib import Path
ROOT=Path(__file__).resolve().parent
from unicore.claude_container_lifecycle import AttemptStore, LifecycleError
from . import project_file_worker as protocol
from .runtime_spec import RuntimeSpec
SOURCE=(ROOT/'project_file_worker.py').read_text()
SOURCE_SHA=hashlib.sha256(SOURCE.encode()).hexdigest()
EXPECTED_SHA='8a27285c9a4aa6e6b402468b7a77ec046881621cbaeefbfba4b963b09e0c64c7'
IMAGE='sha256:ecf79a65543eb81cc58e8a2c35cae080155e2ed05daf71dc0e65beab6b6e7d6b'
LABEL='org.unicore.project-tools'
CMD=['-i','HOME=/home/unicore','PATH=/usr/local/bin:/usr/bin:/bin','python3','-I','-u','-c',SOURCE]
CID=re.compile('[a-f0-9]{64}')
class TransportError(ValueError): pass
class Cancelled(TransportError): pass
class MutationUncertain(TransportError): pass

def strict(raw):
    return json.loads(raw,object_pairs_hook=protocol.pairs,parse_constant=protocol.reject_constant)

def spec(state_dir,*,runtime=None):
    if runtime is not None:
        if type(runtime)is not RuntimeSpec:raise TransportError('typed local runtime required')
        return dict(state_dir=str(Path(state_dir).absolute()),docker=runtime.docker,socket=runtime.socket,image=IMAGE,docker_config=runtime.docker_config,runtime_id=runtime.digest,_runtime=runtime)
    return dict(state_dir=str(Path(state_dir).absolute()),docker='/usr/local/bin/docker',
                socket='unix:///Users/alx/.colima/claude/docker.sock',image=IMAGE,
                docker_config='/Users/alx/.unicore-claude-stand-20261115/d')

def selected_runtime(s):
    runtime=s.get('_runtime')
    if runtime is None:
        if 'runtime_id' in s:raise TransportError('missing runtime capability')
        return None
    if type(runtime)is not RuntimeSpec or s.get('runtime_id')!=runtime.digest or any(s.get(k)!=getattr(runtime,k) for k in ('docker','socket','docker_config')) or s.get('image')!=IMAGE:raise TransportError('runtime spec mismatch')
    return runtime

def env(s):
    runtime=selected_runtime(s)
    if runtime is not None:return runtime.env()
    return {'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/Users/alx','DOCKER_CONFIG':s['docker_config']}

def docker(s,args,timeout=8):
    runtime=selected_runtime(s)
    if runtime is not None:runtime.validate_for_execution()
    r=subprocess.run([s['docker'],'--host',s['socket'],*args],stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=timeout,env=env(s))
    if len(r.stdout)>1024*1024: raise TransportError('daemon response limit')
    return r

class Store(AttemptStore):
    def begin(self,name,s):
        with self.locked(name):
            if self._path(name).exists(): raise TransportError('attempt already exists')
            record=dict(version=3,name=name,socket=s['socket'],image=s['image'],recipe=SOURCE_SHA,phase='intent',cid=None)
            if selected_runtime(s) is not None:record.update(version=4,runtime_id=s['runtime_id'])
            self.write(record)
    def read(self,name):
        fd=os.open(self._path(name),os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            st=os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077 or st.st_nlink!=1 or st.st_size>16384:
                raise TransportError('unsafe record')
            r=strict(f.read(16385))
        if type(r) is not dict or set(r)!=({'version','name','socket','image','recipe','phase','cid'} | ({'runtime_id'} if r.get('version')==4 else set())):
            raise TransportError('record schema')
        if type(r['version']) is not int or r['version'] not in (3,4) or r['name']!=name or r['recipe']!=EXPECTED_SHA:
            raise TransportError('record identity')
        if r['version']==4 and (type(r['runtime_id'])is not str or not CID.fullmatch(r['runtime_id'])):raise TransportError('runtime binding')
        if type(r['phase']) is not str or r['phase'] not in ('intent','creating','created','start_requested','removing','retired'):
            raise TransportError('record phase')
        if type(r['socket']) is not str or not r['socket'].startswith('unix:///') or r['image']!=IMAGE:
            raise TransportError('record runtime')
        if r['cid'] is not None and (type(r['cid']) is not str or not CID.fullmatch(r['cid'])):
            raise TransportError('record cid')
        if r['phase'] in ('created','start_requested','removing') and r['cid'] is None:
            raise TransportError('missing cid')
        if r['phase']=='intent' and r['cid'] is not None: raise TransportError('unexpected cid')
        return r

def inspect_owned(s,r):
    runtime=selected_runtime(s)
    if r.get('runtime_id')!=(runtime.digest if runtime is not None else None):raise TransportError('attempt belongs to another runtime')
    listing=docker(s,['container','ls','--all','--no-trunc','--filter','name=^/'+r['name']+'$','--format','{{.ID}}'])
    if listing.returncode: raise TransportError('listing unavailable')
    ids=listing.stdout.decode('ascii').split()
    if not ids:
        # A renamed known container is NOT proof of absence. Never delete by CID
        # without the original exact-name ownership check above.
        if r['cid'] is not None:
            known=docker(s,['container','ls','--all','--no-trunc','--filter','id='+r['cid'],'--format','{{.ID}}'])
            if known.returncode:raise TransportError('known CID listing unavailable')
            matches=known.stdout.decode('ascii').split()
            if matches:raise TransportError('known CID exists outside owned name; cleanup uncertain')
        return None
    if len(ids)!=1 or not CID.fullmatch(ids[0]): raise TransportError('ambiguous identity')
    result=docker(s,['inspect',ids[0]])
    if result.returncode: raise TransportError('inspect unavailable')
    rows=strict(result.stdout)
    if type(rows) is not list or len(rows)!=1 or type(rows[0]) is not dict: raise TransportError('inspect schema')
    v=rows[0]; config=v.get('Config'); host=v.get('HostConfig')
    if type(config) is not dict or type(config.get('Labels')) is not dict or type(host) is not dict: raise TransportError('inspect shape')
    if (v.get('Id')!=ids[0] or v.get('Name')!='/'+r['name'] or v.get('Image')!=r['image'] or
        config['Labels'].get(LABEL)!=r['name'] or config['Labels'].get(LABEL+'.recipe')!=r['recipe'] or
        (r['cid'] is not None and r['cid']!=ids[0]) or config.get('Entrypoint')!=['/usr/bin/env'] or config.get('Cmd')!=CMD):
        raise TransportError('identity mismatch')
    if (host.get('NetworkMode')!='none' or host.get('PidMode') or host.get('IpcMode')!='private' or
        host.get('Privileged') is not False or host.get('ReadonlyRootfs') is not True or host.get('Binds') or v.get('Mounts') or
        config.get('User')!='1001:1001' or host.get('CapDrop')!=['ALL'] or
        'no-new-privileges' not in host.get('SecurityOpt',[]) or host.get('LogConfig',{}).get('Type')!='none'):
        raise TransportError('isolation mismatch')
    return ids[0]

def retire(s,name):
    store=Store(s['state_dir'])
    try:
        with store.locked(name):
            r=store.read(name)
            if (r['socket'],r['image'])!=(s['socket'],s['image']): return False
            cid=inspect_owned(s,r)  # Even retired records require current absence.
            if cid is None:
                if r['phase'] not in ('intent','retired') and r['cid'] is None: return False
            else:
                r['cid']=cid;r['phase']='removing';store.write(r)
                if docker(s,['rm','--force',cid]).returncode: return False
                if inspect_owned(s,r) is not None:return False
            r['phase']='retired';store.write(r);return True
    except (OSError,ValueError,TypeError,AttributeError,subprocess.SubprocessError): return False

def recover(s):
    store=Store(s['state_dir']); result={}
    paths=sorted(store.root.glob('unicore-sdk-*.json'))
    if len(paths)>4096:raise TransportError('inventory limit')
    for path in paths:
        try:
            with store.owner(path.stem):result[path.stem]=retire(s,path.stem)
        except (OSError,ValueError,TypeError,AttributeError):result[path.stem]=False
    return result

class ContainerTransport:
    def __init__(self,s):
        if SOURCE_SHA!=EXPECTED_SHA:raise TransportError('server source changed')
        self.spec=dict(s);self.store=Store(s['state_dir']);self.name='unicore-sdk-'+str(uuid.uuid4())
        self.phase='new';self.process=None;self.owner=None;self.buffer=b'';self.stderr=0;self.count=0
        self.selected=set();self._busy=threading.Lock();self._stop=threading.Event()
    def _cancel(self,event):
        if self._stop.is_set() or (event is not None and event.is_set()):raise Cancelled('cancelled; container reconciliation required')
    def _exchange(self,value,cancel,limit,timeout=10):
        self._cancel(cancel)
        raw=json.dumps(value,ensure_ascii=True,allow_nan=False,separators=(',',':')).encode()+b'\n'
        if len(raw)>limit:raise TransportError('request limit')
        p=self.process;sent=0;deadline=time.monotonic()+timeout;sel=selectors.DefaultSelector()
        try:
            for pipe,event in ((p.stdin,selectors.EVENT_WRITE),(p.stdout,selectors.EVENT_READ),(p.stderr,selectors.EVENT_READ)):
                os.set_blocking(pipe.fileno(),False);sel.register(pipe,event)
            while time.monotonic()<deadline:
                self._cancel(cancel)
                if b'\n' in self.buffer:
                    frame,self.buffer=self.buffer.split(b'\n',1)
                    if self.buffer:raise TransportError('unsolicited extra frame')
                    if sent!=len(raw):raise TransportError('response before request complete')
                    return strict(frame)
                for key,_ in sel.select(.025):
                    pipe=key.fileobj
                    if pipe is p.stdin:
                        sent+=os.write(pipe.fileno(),raw[sent:sent+65536])
                        if sent==len(raw):sel.unregister(pipe)
                    else:
                        chunk=os.read(pipe.fileno(),65536)
                        if not chunk:raise TransportError('worker disconnected; never replay')
                        if pipe is p.stderr:
                            self.stderr+=len(chunk)
                            if self.stderr>16384:raise TransportError('stderr limit')
                        else:
                            self.buffer+=chunk
                            if len(self.buffer)>protocol.FRAME_BYTES:raise TransportError('response limit')
            raise TransportError('worker deadline')
        finally:sel.close()
    def start(self,files,*,cancel=None):
        if not self._busy.acquire(False):raise TransportError('concurrent call')
        try:
            if self.phase!='new':raise TransportError('single-use transport')
            self.phase='starting';self._cancel(cancel)
            # Validate bytes without filesystem effects. No unselected source paths.
            if type(files) is not list or not 0<len(files)<=64:raise TransportError('files schema')
            total=0
            for f in files:
                if type(f) is not dict or set(f)!={'path','sha256','data'}:raise TransportError('file schema')
                protocol.path_ok(f['path']);data=protocol.decode_blob(f['data']);total+=len(data)
                if f['path'].casefold() in self.selected or protocol.digest(data)!=f['sha256'] or total>protocol.TOTAL_BYTES:raise TransportError('file identity/limit')
                self.selected.add(f['path'].casefold())
            owner=self.store.owner(self.name);owner.__enter__();self.owner=owner;self.store.begin(self.name,self.spec)
            with self.store.locked(self.name):
                r=self.store.read(self.name);r['phase']='creating';self.store.write(r)
                self._cancel(cancel)
                args=['create','--pull=never','--name',self.name,'--label',LABEL+'='+self.name,'--label',LABEL+'.recipe='+SOURCE_SHA,
                    '-i','--read-only','--cap-drop=ALL','--security-opt=no-new-privileges','--user','1001:1001','--network=none',
                    '--ipc=private','--log-driver=none','--pids-limit=32','--memory=256m','--cpus=1','--init',
                    '--tmpfs','/tmp:rw,nosuid,nodev,noexec,size=16m,uid=1001,gid=1001',
                    '--tmpfs','/home/unicore:rw,nosuid,nodev,noexec,size=4m,uid=1001,gid=1001',
                    '--tmpfs','/workspace:rw,nosuid,nodev,noexec,size=32m,uid=1001,gid=1001',
                    '--entrypoint','/usr/bin/env',self.spec['image'],*CMD]
                result=docker(self.spec,args,20);cid=result.stdout.decode('ascii').strip()
                if result.returncode or not CID.fullmatch(cid):raise TransportError('create uncertain; never retry')
                r['cid']=cid;r['phase']='created';self.store.write(r)
                if inspect_owned(self.spec,r)!=cid:raise TransportError('created identity unknown')
                self._cancel(cancel);r['phase']='start_requested';self.store.write(r)
                runtime=selected_runtime(self.spec)
                if runtime is not None:runtime.validate_for_execution()
                self.process=subprocess.Popen([self.spec['docker'],'--host',self.spec['socket'],'start','--attach','--interactive',cid],
                    env=env(self.spec),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            ready=self._exchange({'type':'init','files':files},cancel,protocol.FRAME_BYTES)
            if ready!={'type':'ready','selected':len(files),'shell_enabled':False} or type(ready.get('selected')) is not int or type(ready.get('shell_enabled')) is not bool:
                raise TransportError('ready schema')
            self.phase='ready';return ready
        except BaseException:
            self.phase='failed';self._close_owned();raise
        finally:self._busy.release()
    def call(self,tool,args,*,cancel=None):
        if not self._busy.acquire(False):raise TransportError('concurrent call')
        try:
            if self.phase!='ready' or self.count>=4096:raise TransportError('not ready')
            protocol.validate_call(tool,args)
            if tool!='export' and args['path'].casefold() not in self.selected:raise TransportError('unselected path')
            ident=str(uuid.uuid4());self.count+=1
            reply=self._exchange({'id':ident,'tool':tool,'args':args},cancel,protocol.CALL_BYTES)
            if type(reply) is not dict or reply.get('id')!=ident or type(reply.get('ok')) is not bool:raise TransportError('response identity')
            if reply['ok']:
                if set(reply)!={'id','ok','result'} or type(reply['result']) is not dict:raise TransportError('response schema')
                return reply['result']  # HostSession independently validates/mirrors tool result.
            if reply.get('error')=='mutation_uncertain':raise MutationUncertain('workspace mutation uncertain; no replay')
            raise TransportError('worker rejected request')
        except BaseException:
            self.phase='failed';self._close_owned();raise
        finally:self._busy.release()
    def close(self):
        self._stop.set()
        if not self._busy.acquire(timeout=30):
            return False
        try:return self._close_owned()
        finally:self._busy.release()
    def _close_owned(self):
        success=False
        try:
            if self.owner is not None:success=retire(self.spec,self.name)
            elif self.phase=='new':success=True
            else:
                try:
                    with self.store.owner(self.name):success=retire(self.spec,self.name)
                except (OSError,ValueError):success=False
        finally:
            try:
                if self.process is not None:
                    if self.process.poll() is None:
                        self.process.terminate()
                        try:self.process.wait(timeout=2)
                        except subprocess.TimeoutExpired:self.process.kill();self.process.wait(timeout=2)
                    for pipe in (self.process.stdin,self.process.stdout,self.process.stderr):
                        if pipe and not pipe.closed:pipe.close()
            except (OSError,subprocess.SubprocessError):success=False
            finally:
                if self.owner is not None:self.owner.__exit__(None,None,None);self.owner=None
                self.phase='closed' if success else 'cleanup_uncertain'
        return success
