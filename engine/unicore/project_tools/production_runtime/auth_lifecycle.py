"""Experimental empty-profile lifecycle, no login/model/public network executor.
Auth volumes are NEVER removed. Trusted host/daemon; no exactly-once claim.
"""
import hashlib,json,os,re,stat,subprocess,time,uuid,threading
from pathlib import Path
from .runtime_policy import policy_for_kind
from unicore.project_tools.runtime_spec import RuntimeSpec
from .auth_resource_journal import Journal,JournalError,resource_name
IMAGE='sha256:ecf79a65543eb81cc58e8a2c35cae080155e2ed05daf71dc0e65beab6b6e7d6b'
DOCKER='/usr/local/bin/docker';SOCKET='unix:///Users/alx/.colima/claude/docker.sock'
ENV={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/Users/alx','DOCKER_CONFIG':'/Users/alx/.unicore-claude-stand-20261115/d'}
LABEL='org.unicore.auth-lifecycle-fixture';HEX=re.compile('[a-f0-9]{64}')
class BoundaryError(ValueError):pass

def inspect_caps_match(actual, expected):
 # Docker inspect canonicalizes CHOWN to CAP_CHOWN. No extra capabilities.
 return (actual or []) == ['CAP_'+cap for cap in expected]
def inspect_mount_matches(actual, expected):
 if type(actual) is not dict:return False
 normalized=dict(actual)
 if 'ReadOnly' not in normalized:normalized['ReadOnly']=False
 if type(normalized['ReadOnly']) is not bool:return False
 return normalized==expected

def validate_mount_set(host_mounts,actual_mounts,expected):
 # Docker actual Mounts order is not semantic. Compare exact unique destinations.
 if type(host_mounts)is not list or type(actual_mounts)is not list or len(host_mounts)!=len(expected) or len(actual_mounts)!=len(expected):raise BoundaryError('container mount count')
 wanted={m['Target']:m for m in expected};hosts={};actual={}
 for m in host_mounts:
  if type(m)is not dict or type(m.get('Target'))is not str or m['Target'] in hosts:raise BoundaryError('container mount duplicate or shape')
  hosts[m['Target']]=m
 for m in actual_mounts:
  if type(m)is not dict or type(m.get('Destination'))is not str or m['Destination'] in actual:raise BoundaryError('container mount duplicate or shape')
  actual[m['Destination']]=m
 if set(hosts)!=set(wanted) or set(actual)!=set(wanted):raise BoundaryError('container mount destinations')
 for dest,e in wanted.items():
  a=actual[dest]
  if not inspect_mount_matches(hosts[dest],e):raise BoundaryError('container mount recipe')
  if a.get('Type')!='volume' or a.get('Name')!=e['Source'] or a.get('RW') is not (not e['ReadOnly']):raise BoundaryError('container actual mount')

def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def pairs(rows):
 out={}
 for k,v in rows:
  if k in out:raise BoundaryError('duplicate JSON')
  out[k]=v
 return out

def strict(raw):
 def bad(_):raise BoundaryError('nonfinite')
 return json.loads(raw,object_pairs_hook=pairs,parse_constant=bad)

def docker(args,timeout=8,*,runtime=None):
 if runtime is not None:
  if type(runtime)is not RuntimeSpec:raise BoundaryError('typed runtime required')
  runtime.validate_for_execution()
 p=subprocess.run([runtime.docker if runtime else DOCKER,'--host',runtime.socket if runtime else SOCKET,*args],env=runtime.env() if runtime else ENV,capture_output=True,timeout=timeout)
 if len(p.stdout)>131072 or len(p.stderr)>8192:raise BoundaryError('daemon output bound')
 return p

def require(result):
 if result.returncode:raise BoundaryError('daemon action failed or uncertain')
 return result.stdout

def runtime_identity(runtime=None):
 daemon=require(docker(['info','--format','{{.ID}}'],runtime=runtime)).decode().strip()
 image=require(docker(['image','inspect',IMAGE,'--format','{{.Id}}'],runtime=runtime)).decode().strip()
 if not 1<=len(daemon)<=128 or image!=IMAGE:raise BoundaryError('runtime identity')
 identity={'daemon':daemon,'socket':runtime.socket if runtime else SOCKET,'image':IMAGE}
 if runtime is not None:identity['runtime_spec']=runtime.digest
 return digest(identity)

def private_write(path,value):
 fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
 with os.fdopen(fd,'wb') as f:f.write((json.dumps(value,sort_keys=True)+'\n').encode());f.flush();os.fsync(f.fileno())
 parent=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
 try:os.fsync(parent)
 finally:os.close(parent)

def private_read(path):
 fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
 with os.fdopen(fd,'rb') as f:
  st=os.fstat(f.fileno())
  if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077 or st.st_nlink!=1 or st.st_size>8192:raise BoundaryError('private metadata')
  return strict(f.read(8193))

PROVISION='''import os,sys
root='/volume';marker=sys.argv[1]
if os.listdir(root):raise RuntimeError('not fresh empty volume')
os.mkdir(root+'/profile',0o700)
p=os.open(root+'/profile',os.O_RDONLY|os.O_DIRECTORY)
os.fchown(p,1001,1001);os.fsync(p);os.close(p)
os.mkdir(root+'/policy',0o700)
pf=os.open(root+'/policy/managed-settings.json',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o444)
os.write(pf,sys.argv[2].encode());os.fsync(pf);os.close(pf)
pd=os.open(root+'/policy',os.O_RDONLY|os.O_DIRECTORY);os.fchmod(pd,0o555);os.fsync(pd);os.close(pd)
d=os.open(root,os.O_RDONLY|os.O_DIRECTORY);os.fsync(d)
fd=os.open(root+'/.unicore-profile-marker',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
os.write(fd,marker.encode());os.fsync(fd);os.close(fd)
os.fsync(d);os.close(d)
'''
VERIFY='''import os,stat,sys
root='/volume';fd=os.open(root+'/.unicore-profile-marker',os.O_RDONLY|os.O_NOFOLLOW)
s=os.fstat(fd);data=os.read(fd,65);os.close(fd)
assert stat.S_ISREG(s.st_mode) and s.st_uid==0 and stat.S_IMODE(s.st_mode)==0o600 and s.st_nlink==1 and data.decode()==sys.argv[1]
p=os.lstat(root+'/profile');assert stat.S_ISDIR(p.st_mode) and p.st_uid==1001 and p.st_gid==1001 and stat.S_IMODE(p.st_mode)==0o700
import hashlib
fd=os.open(root+'/policy/managed-settings.json',os.O_RDONLY|os.O_NOFOLLOW);ps=os.fstat(fd);raw=os.read(fd,65537);os.close(fd)
assert stat.S_ISREG(ps.st_mode) and ps.st_uid==0 and stat.S_IMODE(ps.st_mode)==0o444 and ps.st_nlink==1 and hashlib.sha256(raw).hexdigest()==sys.argv[2]
print('PROFILE_MARKER_VERIFIED')
'''
WAIT=(Path(__file__).with_name('duplex_carrier.py')).read_text()

class Profile:
 def __init__(self,root,*,new=False,policy_kind='production',runtime=None):
  if runtime is not None and type(runtime)is not RuntimeSpec:raise BoundaryError('typed runtime required')
  self.runtime=runtime
  policy_for_kind(policy_kind)
  self.root=Path(root)
  if self.root.resolve()!=self.root:raise BoundaryError('canonical private root')
  s=self.root.stat()
  if s.st_uid!=os.getuid() or s.st_mode&0o077:raise BoundaryError('private root required')
  self.journal=Journal(self.root/'journal')
  try:
   if new:
    plan={'version':2,'policy_kind':policy_kind,'profile':str(uuid.uuid4()),'marker':os.urandom(32).hex(),'image':IMAGE,'runtime':runtime_identity(self.runtime)}
    private_write(self.root/'profile.json',plan)
   self.plan=private_read(self.root/'profile.json')
   if set(self.plan)!={'version','policy_kind','profile','marker','image','runtime'} or type(self.plan['version']) is not int or self.plan['version']!=2:raise BoundaryError('profile schema')
   if str(uuid.UUID(self.plan['profile']))!=self.plan['profile'] or type(self.plan['marker'])is not str or not HEX.fullmatch(self.plan['marker']) or type(self.plan['runtime'])is not str or not HEX.fullmatch(self.plan['runtime']) or self.plan['image']!=IMAGE:raise BoundaryError('profile identity')
   self.policy=policy_for_kind(self.plan['policy_kind'])
   if self.policy.kind!=policy_kind:raise BoundaryError('policy purpose mismatch')
   self.profile=self.plan['profile'];self.name=resource_name(self.profile,'auth');self.recipe=digest({'profile':self.plan,'managed_policy_sha':self.policy.sha})
  except BaseException:
   self.journal.close();raise
 def docker(self,args,timeout=8):return docker(args,timeout,runtime=self.runtime)
 def process_argv(self,args):
  if self.runtime is not None:self.runtime.validate_for_execution()
  return [self.runtime.docker if self.runtime else DOCKER,'--host',self.runtime.socket if self.runtime else SOCKET,*args]
 def process_env(self):return self.runtime.env() if self.runtime else dict(ENV)
 def check_runtime(self):
  if runtime_identity(self.runtime)!=self.plan['runtime']:raise BoundaryError('daemon changed')
 def advance(self,r,event,**kw):return self.journal.advance(r['attempt'],r['role'],expected_revision=r['revision'],event=event,**kw)
 def volume_metadata(self):
  values=strict(require(self.docker(['volume','inspect',self.name])))
  if type(values) is not list or len(values)!=1 or type(values[0]) is not dict:raise BoundaryError('volume shape')
  v=values[0]
  if v.get('Name')!=self.name or v.get('Driver')!='local' or v.get('Scope')!='local' or v.get('Options') not in (None,{}):raise BoundaryError('volume metadata')
  labels=v.get('Labels')
  if type(labels) is not dict or labels.get(LABEL)!=self.profile or labels.get(LABEL+'.marker')!=self.plan['marker'] or labels.get(LABEL+'.recipe')!=self.recipe:raise BoundaryError('volume labels')
  if type(v.get('CreatedAt')) is not str or not v['CreatedAt']:raise BoundaryError('volume timestamp')
  return {'name':self.name,'driver':'local','created_at':v['CreatedAt'],'marker':self.plan['marker'],'recipe':self.recipe}
 def create(self):
  with self.journal.owner(self.profile,'auth'):
   self.check_runtime();r=self.journal.begin(self.profile,'auth',image=IMAGE,recipe=self.recipe,runtime=self.plan['runtime'])
   # Exact-name preexistence blocks, never initialize an unknown existing volume.
   names=require(self.docker(['volume','ls','--filter','name=^'+self.name+'$','--format','{{.Name}}'])).split()
   if names:raise BoundaryError('volume already exists; retain unknown')
   r=self.advance(r,'create_requested')
   try:
    result=require(self.docker(['volume','create','--driver','local','--label',LABEL+'='+self.profile,'--label',LABEL+'.marker='+self.plan['marker'],'--label',LABEL+'.recipe='+self.recipe,self.name])).decode().strip()
    if result!=self.name:raise BoundaryError('volume create uncertain')
    meta=self.volume_metadata()
    helper=Controller(self,'provision')
    try:helper.start();helper.wait_result()
    finally:
     if not helper.close():raise BoundaryError('provision helper cleanup uncertain')
    self._verify_marker_unlocked()
    r=self.advance(r,'identity_confirmed',identity=digest(meta));r=self.advance(r,'retain')
    return r
   except BaseException:
    current=self.journal.read(self.profile,'auth')
    if current['phase'] not in ('retained','uncertain'):self.advance(current,'uncertain')
    raise
 def _verify_marker_unlocked(self):
  helper=Controller(self,'verify')
  try:helper.start();out=helper.wait_result();assert out==b'PROFILE_MARKER_VERIFIED\n'
  finally:
   if not helper.close():raise BoundaryError('verify helper cleanup uncertain')
 def require_no_unresolved_controllers(self):
  # Caller holds profile owner. Read the pinned journal, not its replaceable path.
  names=os.listdir(self.journal.fd)
  if len(names)>4096:raise BoundaryError('controller journal bound; explicit recovery required')
  rows=[]
  for name in names:
   if not name.endswith('-controller.json'):continue
   attempt=name.removeprefix('unicore-auth-').removesuffix('-controller.json')
   r=self.journal.read(attempt,'controller')
   if r['phase']!='retired':raise BoundaryError('unresolved controller; explicit recovery required')
   rows.append(r)
  # Retired is historical. Confirm current absence by both name and full CID.
  inventory=require(self.docker(['ps','-a','--no-trunc','--format','{{.ID}} {{.Names}}'])).decode().splitlines()
  ids=set();current_names=set()
  for line in inventory:
   fields=line.split()
   if len(fields)!=2 or not HEX.fullmatch(fields[0]):raise BoundaryError('container inventory shape')
   ids.add(fields[0]);current_names.add(fields[1])
  if any(r['identity'] in ids or r['name'] in current_names for r in rows):raise BoundaryError('retired container present; explicit recovery required')
  if require(self.docker(['ps','-a','--no-trunc','--filter','label='+LABEL+'.profile='+self.profile,'--format','{{.ID}}'])).strip():raise BoundaryError('profile container present; explicit recovery required')
 def verify(self):
  self.check_runtime();r=self.journal.read(self.profile,'auth')
  if r['recipe']!=self.recipe or r['runtime']!=self.plan['runtime']:raise BoundaryError('profile journal identity')
  meta=self.volume_metadata();self._verify_marker_unlocked()
  if r['identity']!=digest(meta) or r['phase']!='retained':raise BoundaryError('profile not verified retained')
  return r
 def recover(self):
  # No create/provision replay. Marker absent/change is a retained blocked state.
  with self.journal.owner(self.profile,'auth'):
   self.check_runtime();r=self.journal.read(self.profile,'auth');meta=self.volume_metadata();self._verify_marker_unlocked()
   if r['identity'] is None and r['phase'] in ('creating','uncertain'):r=self.advance(r,'identity_confirmed',identity=digest(meta))
   if r['identity']!=digest(meta):raise BoundaryError('volume generation changed; retained blocked')
   if r['phase']=='created':r=self.advance(r,'retain')
   if r['phase']!='retained':raise BoundaryError('profile unreconciled; retain')
   return r

class Controller:
 def __init__(self,profile,purpose,*,attempt=None):
  self.docker=profile.docker
  if purpose not in ('provision','verify','native'):raise BoundaryError('purpose')
  self.profile=profile;self.purpose=purpose;self.attempt=attempt or str(uuid.uuid4());self.name=resource_name(self.attempt,'controller');self.owner=None;self.profile_owner=None;self.client=None;self.started=False;self._lock=threading.RLock();self._stop=threading.Event();self.cleanup_stage='not_started';self.cleanup_error=None
  self.command=['-i','PATH=/usr/local/bin:/usr/bin:/bin','HOME=/home/unicore','CLAUDE_CONFIG_DIR=/auth','python3','-I','-u','-c',{'provision':PROVISION,'verify':VERIFY,'native':WAIT}[purpose]]
  if purpose!='native':self.command.extend([profile.plan['marker'],profile.policy.data.decode() if purpose=='provision' else profile.policy.sha])
  self.user='1001:1001' if purpose=='native' else '0:0';self.caps=['CHOWN'] if purpose=='provision' else []
  self.mount={'Type':'volume','Source':profile.name,'Target':'/auth' if purpose=='native' else '/volume','ReadOnly':purpose=='verify','VolumeOptions':{'NoCopy':True,**({'Subpath':'profile'} if purpose=='native' else {})}}
  self.policy_mount={'Type':'volume','Source':profile.name,'Target':'/etc/claude-code','ReadOnly':True,'VolumeOptions':{'NoCopy':True,'Subpath':'policy'}}
  self.recipe=digest({'version':5,'policy_sha':profile.policy.sha,'policy_kind':profile.policy.kind,'policy_mount':self.policy_mount if purpose=='native' else None,'purpose':purpose,'command':self.command,'profile':profile.plan,'mount':self.mount,'user':self.user,'caps':self.caps})
  self.planpath=profile.root/(self.name+'.plan.json')
  if attempt is None:private_write(self.planpath,{'purpose':purpose,'attempt':self.attempt,'recipe':self.recipe})
  elif private_read(self.planpath)!={'purpose':purpose,'attempt':self.attempt,'recipe':self.recipe}:raise BoundaryError('controller plan mismatch')
 def inspect_owned(self,record):
  ids=require(self.docker(['ps','-a','--no-trunc','--filter','name=^/'+self.name+'$','--format','{{.ID}}'])).decode().split()
  if not ids:
   if record['identity'] is not None:
    known=require(self.docker(['ps','-a','--no-trunc','--filter','id='+record['identity'],'--format','{{.ID}}'])).strip()
    if known:raise BoundaryError('known CID renamed; uncertain')
   return None
  if len(ids)!=1 or not HEX.fullmatch(ids[0]):raise BoundaryError('container ambiguous')
  values=strict(require(self.docker(['inspect',ids[0]])));v=values[0] if type(values)is list and len(values)==1 else None
  if type(v)is not dict:raise BoundaryError('inspect shape')
  c=v.get('Config');h=v.get('HostConfig')
  if type(c)is not dict or type(h)is not dict or type(c.get('Labels'))is not dict:raise BoundaryError('inspect config shape')
  if v.get('Id')!=ids[0] or record['identity'] not in (None,ids[0]) or v.get('Name')!='/'+self.name or v.get('Image')!=IMAGE or c['Labels'].get(LABEL)!=self.name or c['Labels'].get(LABEL+'.recipe')!=self.recipe or c['Labels'].get(LABEL+'.profile')!=self.profile.profile or c.get('Cmd')!=self.command or c.get('Entrypoint')!=['/usr/bin/env']:raise BoundaryError('container identity')
  if c.get('User')!=self.user or h.get('ReadonlyRootfs') is not True or h.get('NetworkMode')!='none' or h.get('PidMode') or h.get('IpcMode')!='private' or h.get('Binds') or h.get('Privileged') is not False or h.get('CapDrop')!=['ALL'] or not inspect_caps_match(h.get('CapAdd'),self.caps) or 'no-new-privileges' not in h.get('SecurityOpt',[]):raise BoundaryError('container isolation')
  expected=[self.mount]+([self.policy_mount] if self.purpose=='native' else [])
  validate_mount_set(h.get('Mounts'),v.get('Mounts'),expected)
  return ids[0]
 def start(self):
  with self._lock:return self._start_locked()
 def _check_stop(self):
  if self._stop.is_set():raise BoundaryError('controller cancelled')
 def _start_locked(self):
  self._check_stop()
  if self.started:raise BoundaryError('single use')
  self.started=True
  try:
   self.profile.check_runtime();self._check_stop()
   if self.purpose=='native':
    lease=self.profile.journal.owner(self.profile.profile,'auth');lease.__enter__();self.profile_owner=lease
    self.profile.require_no_unresolved_controllers();self._check_stop();self.profile.verify()
   lease=self.profile.journal.owner(self.attempt,'controller');lease.__enter__();self.owner=lease
   r=self.profile.journal.begin(self.attempt,'controller',image=IMAGE,recipe=self.recipe,runtime=self.profile.plan['runtime']);r=self.profile.advance(r,'create_requested')
   mount='type=volume,source='+self.profile.name+',target='+self.mount['Target']+',volume-nocopy'
   if self.purpose=='verify':mount+=',readonly'
   if self.purpose=='native':mount+=',volume-subpath=profile'
   args=['create','--pull=never','--name',self.name,'--label',LABEL+'='+self.name,'--label',LABEL+'.recipe='+self.recipe,'--label',LABEL+'.profile='+self.profile.profile,'-i','--read-only','--user',self.user,'--network=none','--ipc=private','--cap-drop=ALL','--security-opt=no-new-privileges','--pids-limit=64','--memory=512m','--cpus=1','--log-driver=none','--tmpfs','/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777','--tmpfs','/home/unicore:rw,nosuid,nodev,noexec,size=32m,uid=1001,gid=1001,mode=700','--mount',mount]
   if self.purpose=='native':args+=['--mount','type=volume,source='+self.profile.name+',target=/etc/claude-code,readonly,volume-nocopy,volume-subpath=policy']
   if self.caps:args+=['--cap-add=CHOWN']
   self._check_stop()
   cid=require(self.docker(args+['--entrypoint','/usr/bin/env',IMAGE,*self.command],timeout=15)).decode().strip()
   if not HEX.fullmatch(cid):raise BoundaryError('CID uncertain')
   r=self.profile.advance(r,'identity_confirmed',identity=cid)
   if self.inspect_owned(r)!=cid:raise BoundaryError('create inspect failed')
   self.profile.check_runtime();self._check_stop();r=self.profile.advance(r,'start_requested')
   self.client=subprocess.Popen(self.profile.process_argv(['start','-ai',cid]),env=self.profile.process_env(),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
   r=self.profile.advance(r,'started');self._check_stop();return cid
  except BaseException:
   if self.owner is not None:
    try:
     r=self.profile.journal.read(self.attempt,'controller')
     if r['phase']!='uncertain':self.profile.advance(r,'uncertain')
    except FileNotFoundError:pass
   raise
 def recover(self):
  with self._lock:return self._recover_locked()
 def _recover_locked(self):
  if self.started:raise BoundaryError('already used')
  self.started=True
  lease=self.profile.journal.owner(self.attempt,'controller');lease.__enter__();self.owner=lease
  return self.close()
 def wait_result(self):
  out,err=self.client.communicate(timeout=5)
  if self.client.returncode or len(out)>1024 or len(err)>1024:raise BoundaryError('helper failed')
  return out
 def close(self):
  self._stop.set()
  with self._lock:return self._close_locked()
 def _close_locked(self):
  if not self.started:return True
  if self.owner is None:
   try:
    lease=self.profile.journal.owner(self.attempt,'controller');lease.__enter__();self.owner=lease
   except (OSError,ValueError):return False
  try:
   self.cleanup_stage='attach';attach_ok=True
   if self.client:
    try:
     if self.client.poll() is None:
      self.client.terminate()
      try:self.client.wait(timeout=2)
      except subprocess.TimeoutExpired:self.client.kill();self.client.wait(timeout=2)
    except (OSError,ValueError,subprocess.SubprocessError):attach_ok=False
    for stream in (self.client.stdin,self.client.stdout,self.client.stderr):
     try:
      if stream:stream.close()
     except (OSError,ValueError):attach_ok=False
   self.cleanup_stage='runtime';self.profile.check_runtime();self.cleanup_stage='journal';r=self.profile.journal.read(self.attempt,'controller')
   if r['recipe']!=self.recipe or r['runtime']!=self.profile.plan['runtime']:raise BoundaryError('journal identity')
   self.cleanup_stage='inspect';cid=self.inspect_owned(r)
   if cid is None:
    if r['identity'] is None:return False # Unknown create with no discoveredCID remains uncertain.
   elif r['identity'] is None:r=self.profile.advance(r,'identity_confirmed',identity=cid)
   if r['phase']=='retired':return cid is None and attach_ok
   self.cleanup_stage='stop_journal'
   if r['phase']!='stopping':r=self.profile.advance(r,'stop_requested')
   self.cleanup_stage='remove'
   if cid is not None:require(self.docker(['rm','--force',cid]))
   self.cleanup_stage='absence'
   if self.inspect_owned(r) is not None:raise BoundaryError('absence not verified')
   self.profile.advance(r,'absence_confirmed',absence_verified=True);self.cleanup_stage='retired';self.cleanup_error=None if attach_ok else 'AttachCleanupUncertain';return attach_ok
  except (OSError,ValueError,subprocess.SubprocessError) as error:
   self.cleanup_error=type(error).__name__;return False
  finally:
   if self.owner:self.owner.__exit__(None,None,None);self.owner=None
   if self.profile_owner:self.profile_owner.__exit__(None,None,None);self.profile_owner=None
