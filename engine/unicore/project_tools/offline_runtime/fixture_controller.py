"""Offline dummy HTTP/native-controller fixture ONLY; no live auth/network."""
import hashlib,json,os,stat,subprocess,time,uuid,threading
from pathlib import Path
from unicore.claude_container_lifecycle import AttemptStore
from unicore.project_tools.container_transport import docker,env,spec,strict,CID,TransportError
ROOT=Path(__file__).resolve().parent
SOURCE=(ROOT/'fake_server.py').read_text();SHA=hashlib.sha256(SOURCE.encode()).hexdigest()
EXPECTED_SHA='003e5525096f273ea2c74067d79a3913df4907fb7b15e6c7375ca929fba1c67c'
if SHA!=EXPECTED_SHA:raise TransportError('offline fixture recipe changed')
LABEL='org.unicore.project-native-fixture'
CMD=['-i','PATH=/usr/local/bin:/usr/bin:/bin','HOME=/home/unicore','python3','-I','-u','-c',SOURCE]

class Store(AttemptStore):
    def begin(self,name,s):
        with self.locked(name):
            if self._path(name).exists():raise TransportError('used controller identity')
            self.write(dict(version=4,name=name,socket=s['socket'],image=s['image'],recipe=SHA,phase='intent',cid=None))
    def read(self,name):
        fd=os.open(self._path(name),os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            st=os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077 or st.st_nlink!=1 or st.st_size>16384:raise TransportError('unsafe controller record')
            r=strict(f.read(16385))
        if type(r) is not dict or set(r)!={'version','name','socket','image','recipe','phase','cid'}:raise TransportError('controller schema')
        if type(r['version']) is not int or r['version']!=4 or r['name']!=name or r['recipe']!=SHA:raise TransportError('controller identity')
        if type(r['socket']) is not str or not r['socket'].startswith('unix:///') or type(r['image']) is not str or not r['image'].startswith('sha256:') or not CID.fullmatch(r['image'][7:]):raise TransportError('controller runtime')
        if type(r['phase']) is not str or r['phase'] not in ('intent','creating','created','start_requested','removing','retired'):raise TransportError('controller phase')
        if r['cid'] is not None and (type(r['cid']) is not str or not CID.fullmatch(r['cid'])):raise TransportError('controller CID')
        if r['phase'] in ('created','start_requested','removing') and r['cid'] is None:raise TransportError('controller missing CID')
        if r['phase']=='intent' and r['cid'] is not None:raise TransportError('controller unexpected CID')
        return r

def inspect(s,r):
    listing=docker(s,['container','ls','--all','--no-trunc','--filter','name=^/'+r['name']+'$','--format','{{.ID}}'])
    if listing.returncode:raise TransportError('controller inventory unavailable')
    ids=listing.stdout.decode('ascii').split()
    if not ids:
        if r['cid'] is not None:
            known=docker(s,['container','ls','--all','--no-trunc','--filter','id='+r['cid'],'--format','{{.ID}}'])
            if known.returncode or known.stdout.strip():raise TransportError('controller CID absence unverified')
        return None
    if len(ids)!=1 or not CID.fullmatch(ids[0]):raise TransportError('controller identity ambiguous')
    result=docker(s,['inspect',ids[0]])
    if result.returncode:raise TransportError('controller inspect unavailable')
    rows=strict(result.stdout)
    if type(rows) is not list or len(rows)!=1 or type(rows[0]) is not dict:raise TransportError('controller inspect shape')
    v=rows[0];c=v.get('Config');h=v.get('HostConfig')
    if type(c) is not dict or type(c.get('Labels')) is not dict or type(h) is not dict:raise TransportError('controller config shape')
    if (v.get('Id')!=ids[0] or v.get('Name')!='/'+r['name'] or v.get('Image')!=r['image'] or
        c['Labels'].get(LABEL)!=r['name'] or c['Labels'].get(LABEL+'.recipe')!=SHA or
        r['cid'] is not None and r['cid']!=ids[0] or c.get('Entrypoint')!=['/usr/bin/env'] or c.get('Cmd')!=CMD):raise TransportError('controller identity mismatch')
    if (h.get('NetworkMode')!='none' or h.get('PidMode') or h.get('IpcMode')!='private' or
        h.get('ReadonlyRootfs') is not True or h.get('Privileged') is not False or h.get('Binds') or v.get('Mounts') or
        c.get('User')!='1001:1001' or h.get('CapDrop')!=['ALL'] or 'no-new-privileges' not in h.get('SecurityOpt',[])):
        raise TransportError('controller isolation mismatch')
    return ids[0]

def retire(s,name):
    store=Store(s['state_dir'])
    try:
        with store.locked(name):
            r=store.read(name)
            if (r['socket'],r['image'])!=(s['socket'],s['image']):return False
            cid=inspect(s,r)
            if cid is None:
                if r['phase'] not in ('intent','retired') and r['cid'] is None:return False
            else:
                r['cid']=cid;r['phase']='removing';store.write(r)
                if docker(s,['rm','--force',cid]).returncode or inspect(s,r) is not None:return False
            r['phase']='retired';store.write(r);return True
    except (OSError,ValueError,TypeError,AttributeError,subprocess.SubprocessError):return False

def recover(s):
    store=Store(s['state_dir']);out={};records=list(store.root.glob('unicore-sdk-*.json'))
    if len(records)>4096:raise TransportError('inventory bound')
    for p in records:
        try:
            with store.owner(p.stem):out[p.stem]=retire(s,p.stem)
        except (OSError,ValueError):out[p.stem]=False
    return out

class ControllerFixture:
    def __init__(self,state):
        self.spec=spec(state);self.store=Store(self.spec['state_dir']);self.name='unicore-sdk-'+str(uuid.uuid4())
        self.owner=None;self.client=None;self.started=False;self._busy=threading.Lock();self._stop=threading.Event()
    def _check_stop(self):
        if self._stop.is_set():raise TransportError('controller stopped')
    def start(self):
        if not self._busy.acquire(False):raise TransportError('controller busy')
        try:return self._start_owned()
        finally:self._busy.release()
    def _start_owned(self):
        self._check_stop()
        if self.started:raise TransportError('controller single use')
        self.started=True;owner=self.store.owner(self.name);owner.__enter__();self.owner=owner
        try:
            self.store.begin(self.name,self.spec)
            with self.store.locked(self.name):
                r=self.store.read(self.name);self._check_stop()
                if r['phase']!='intent':raise TransportError('controller not intent')
                r['phase']='creating';self.store.write(r)
                args=['create','--pull=never','--name',self.name,'--label',LABEL+'='+self.name,'--label',LABEL+'.recipe='+SHA,
                    '-i','--read-only','--cap-drop=ALL','--security-opt=no-new-privileges','--user','1001:1001','--network=none','--ipc=private',
                    '--log-driver=none','--pids-limit=128','--memory=1g','--cpus=1','--init',
                    '--tmpfs','/tmp:rw,nosuid,nodev,noexec,size=64m,uid=1001,gid=1001','--tmpfs','/workspace:rw,nosuid,nodev,noexec,size=32m,uid=1001,gid=1001',
                    '--tmpfs','/home/unicore:rw,nosuid,nodev,noexec,size=64m,uid=1001,gid=1001','--entrypoint','/usr/bin/env',self.spec['image'],*CMD]
                result=docker(self.spec,args,20);cid=result.stdout.decode('ascii').strip()
                if result.returncode or not CID.fullmatch(cid):raise TransportError('controller create uncertain')
                r['cid']=cid;r['phase']='created';self.store.write(r)
                if inspect(self.spec,r)!=cid:raise TransportError('controller create unverified')
                self._check_stop();r['phase']='start_requested';self.store.write(r)
                self.client=subprocess.Popen([self.spec['docker'],'--host',self.spec['socket'],'start','--attach','--interactive',cid],env=env(self.spec),stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                self._check_stop()
                health=docker(self.spec,['exec',cid,'python3','-c','import urllib.request;urllib.request.urlopen("http://127.0.0.1:18080/health",timeout=1).read()'],timeout=min(2,max(.01,deadline-time.monotonic())))
                if health.returncode==0:
                    self._check_stop();return self.name
                time.sleep(.05)
            raise TransportError('controller health failed')
        except BaseException:self._close_owned();raise
    def close(self):
        self._stop.set()
        if not self._busy.acquire(timeout=35):return False
        try:return self._close_owned()
        finally:self._busy.release()
    def _close_owned(self):
        success=False
        try:
            if self.owner is not None:success=retire(self.spec,self.name)
            elif not self.started:success=True
            else:
                with self.store.owner(self.name):success=retire(self.spec,self.name)
        finally:
            try:
                if self.client is not None:
                    if self.client.poll() is None:
                        self.client.terminate()
                        try:self.client.wait(timeout=2)
                        except subprocess.TimeoutExpired:self.client.kill();self.client.wait(timeout=2)
                    if self.client.stdin:self.client.stdin.close()
            finally:
                if self.owner is not None:self.owner.__exit__(None,None,None);self.owner=None
        return success
