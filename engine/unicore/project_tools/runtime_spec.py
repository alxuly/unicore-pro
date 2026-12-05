"""Explicit local installed-runtime identity, not vendor trust or auth readiness.

No automatic discovery, subprocess, daemon probe, environment inheritance or
hashing on import/deserialization/status. Setup is an explicit filesystem action.
The operator trusts selected binaries/daemon/private namespace; malicious same-UID
writers/admins are outside this boundary. Existing runtime updates fail closed.
"""
from dataclasses import dataclass
import hashlib,json,os,re,stat,uuid
from pathlib import Path
from unicore.native_project_staging import DIR,_absolute_dir,_outside_source
IMAGE='sha256:ecf79a65543eb81cc58e8a2c35cae080155e2ed05daf71dc0e65beab6b6e7d6b'
PIN_NAMES=('config_dir','config_file','docker','home','node','socket')
class RuntimeSpecError(ValueError):pass

def _path(value):
    if type(value)is not str or not value.startswith('/') or len(value)>4096 or '\\' in value or any(ord(c)<32 or ord(c)==127 for c in value) or os.path.normpath(value)!=value:raise RuntimeSpecError('invalid local path')
    return value

def _pairs(rows):
    result={}
    for key,value in rows:
        if key in result:raise RuntimeSpecError('duplicate metadata key')
        result[key]=value
    return result

def _pin(path,kind):
    # Explicit setup canonicalizes chosen symlinks once; execution refuses new ones.
    p=Path(path)
    if str(p.resolve(strict=True))!=str(p):raise RuntimeSpecError('runtime path no longer canonical')
    if kind=='directory':
        fd=_absolute_dir(path)
    else:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK) if kind!='socket' else None
    try:
        s=os.fstat(fd) if fd is not None else os.stat(path,follow_symlinks=False)
        if kind=='directory':
            if s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)!=0o700:raise RuntimeSpecError('private runtime directory required')
        elif kind=='socket':
            if not stat.S_ISSOCK(s.st_mode) or s.st_uid not in (0,os.getuid()):raise RuntimeSpecError('owned local Unix socket required')
        else:
            if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_uid not in (0,os.getuid()):raise RuntimeSpecError('regular owned runtime file required')
            if kind=='executable' and (not s.st_mode&0o111 or s.st_mode&0o022 or s.st_size>256*1024*1024):raise RuntimeSpecError('unsafe runtime executable')
            if kind=='config' and (s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)!=0o600 or s.st_size!=3):raise RuntimeSpecError('empty private Docker config required')
        digest=''
        if kind in ('executable','config'):
            h=hashlib.sha256();count=0
            while True:
                chunk=os.read(fd,65536)
                if not chunk:break
                count+=len(chunk)
                if count>s.st_size:raise RuntimeSpecError('runtime file grew')
                h.update(chunk)
            after=os.fstat(fd)
            if (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise RuntimeSpecError('runtime file changed')
            digest=h.hexdigest()
            if kind=='config' and digest!=hashlib.sha256(b'{}\n').hexdigest():raise RuntimeSpecError('nonempty Docker config refused')
        return (s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_size if digest else 0,s.st_mtime_ns if digest else 0,digest)
    finally:
        if fd is not None:os.close(fd)

@dataclass(frozen=True)
class RuntimeSpec:
    docker: str
    node: str
    socket: str
    home: str
    docker_config: str
    pins: tuple
    def __post_init__(self):
        for v in (self.docker,self.node,self.home,self.docker_config):_path(v)
        if type(self.socket)is not str or not self.socket.startswith('unix:///'):raise RuntimeSpecError('local Unix endpoint only')
        _path(self.socket[7:])
        if type(self.pins)is not tuple or tuple(x[0] for x in self.pins if type(x)is tuple and len(x)==2)!=PIN_NAMES:raise RuntimeSpecError('runtime pin schema')
        for name,pin in self.pins:
            if type(pin)is not tuple or len(pin)!=7 or any(type(x)is not int or x<0 for x in pin[:6]) or type(pin[6])is not str or (pin[6] and not re.fullmatch('[0-9a-f]{64}',pin[6])):raise RuntimeSpecError('invalid runtime pin')
    def to_bytes(self):
        return json.dumps(dict(version=1,docker=self.docker,node=self.node,socket=self.socket,home=self.home,docker_config=self.docker_config,image=IMAGE,cli_version='2.1.311',sdk_version='0.3.311',pins=dict(self.pins)),sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()
    def to_handoff_bytes(self):
        value=json.loads(self.to_bytes())
        value['pins']={k:[str(x) for x in pin[:6]]+[pin[6]] for k,pin in self.pins}
        raw=json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()
        if len(raw)>4096:raise RuntimeSpecError('private runtime handoff limit')
        return raw
    @property
    def digest(self):return hashlib.sha256(self.to_bytes()).hexdigest()
    @classmethod
    def from_bytes(cls,raw):
        try:
            if type(raw)is not bytes or len(raw)>16384:raise RuntimeSpecError('metadata bound')
            def bad(_):raise RuntimeSpecError('nonfinite metadata')
            v=json.loads(raw.decode('utf-8'),object_pairs_hook=_pairs,parse_constant=bad)
            if type(v)is not dict or set(v)!={'version','docker','node','socket','home','docker_config','image','cli_version','sdk_version','pins'} or type(v['version'])is not int or v['version']!=1 or v['image']!=IMAGE or v['cli_version']!='2.1.311' or v['sdk_version']!='0.3.311' or type(v['pins'])is not dict or set(v['pins'])!=set(PIN_NAMES):raise RuntimeSpecError('runtime schema')
            return cls(v['docker'],v['node'],v['socket'],v['home'],v['docker_config'],tuple((k,tuple(v['pins'][k])) for k in PIN_NAMES))
        except (ValueError,TypeError,UnicodeError,RecursionError,KeyError) as e:raise RuntimeSpecError('invalid runtime metadata') from e
    def env(self):return {'PATH':'/usr/bin:/bin','HOME':self.home,'DOCKER_CONFIG':self.docker_config}
    def validate_for_execution(self):
        locations={'docker':(self.docker,'executable'),'node':(self.node,'executable'),'socket':(self.socket[7:],'socket'),'home':(self.home,'directory'),'config_dir':(self.docker_config,'directory'),'config_file':(str(Path(self.docker_config)/'config.json'),'config')}
        try:
            if set(os.listdir(self.docker_config))!={'config.json'}:raise RuntimeSpecError('Docker config contains unexpected files')
            for name,pin in self.pins:
                if _pin(*locations[name])!=pin:raise RuntimeSpecError('runtime identity changed')
        except (OSError,ValueError) as e:raise RuntimeSpecError('selected local runtime no longer verified') from e
        return self

def prepare_existing_runtime(*,docker,node,socket_path,private_parent,project_roots):
    """Explicit trusted-operator setup; never executes or copies credential config."""
    try:
        if type(project_roots) not in (tuple,list) or not 1<=len(project_roots)<=32:raise RuntimeSpecError('explicit excluded project roots required')
        for selected in (docker,node,socket_path):_path(os.fspath(selected))
        docker=str(Path(docker).resolve(strict=True));node=str(Path(node).resolve(strict=True));socket_path=str(Path(socket_path).resolve(strict=True))
        binary_pins={'docker':_pin(docker,'executable'),'node':_pin(node,'executable'),'socket':_pin(socket_path,'socket')}
        pfd=_absolute_dir(private_parent)
        try:
            _pin(str(private_parent),'directory')
            for project in project_roots:
                source=_absolute_dir(project)
                try:s=os.fstat(source);_outside_source(pfd,(s.st_dev,s.st_ino))
                finally:os.close(source)
            name='local-runtime-'+uuid.uuid4().hex;os.mkdir(name,0o700,dir_fd=pfd);os.fsync(pfd)
            dfd=os.open(name,DIR,dir_fd=pfd)
            try:
                for child in ('home','docker'):
                    os.mkdir(child,0o700,dir_fd=dfd);os.fsync(dfd)
                cfd=os.open('docker',DIR,dir_fd=dfd)
                try:
                    f=os.open('config.json',os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600,dir_fd=cfd)
                    try:os.write(f,b'{}\n');os.fsync(f)
                    finally:os.close(f)
                    os.fsync(cfd)
                finally:os.close(cfd)
                os.fsync(dfd)
            finally:os.close(dfd)
            os.fsync(pfd)
        finally:os.close(pfd)
        root=Path(private_parent)/name;home=str(root/'home');config=str(root/'docker')
        pins={**binary_pins,'home':_pin(home,'directory'),'config_dir':_pin(config,'directory'),'config_file':_pin(str(Path(config)/'config.json'),'config')}
        result=RuntimeSpec(docker,node,'unix://'+socket_path,home,config,tuple(sorted(pins.items())))
        rootfd=_absolute_dir(root)
        try:
            f=os.open('runtime.json',os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600,dir_fd=rootfd)
            try:
                raw=result.to_bytes()
                if os.write(f,raw)!=len(raw):raise RuntimeSpecError('metadata write incomplete')
                os.fsync(f)
            finally:os.close(f)
            os.fsync(rootfd)
        finally:os.close(rootfd)
        return result
    except (OSError,ValueError) as e:raise RuntimeSpecError('explicit local runtime setup failed; any fresh partial directory retained') from e


def load_runtime_spec(path):
    """Read explicitly selected own metadata only; no hashing/probing/autodiscovery."""
    p=Path(path);_path(str(p));parent=_absolute_dir(p.parent)
    try:
        s=os.fstat(parent)
        if s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)!=0o700:raise RuntimeSpecError('private metadata parent required')
        fd=os.open(p.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=parent)
        try:
            before=os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.getuid() or stat.S_IMODE(before.st_mode)!=0o600 or before.st_nlink!=1 or before.st_size>16384:raise RuntimeSpecError('unsafe runtime metadata')
            data=os.read(fd,16385);after=os.fstat(fd)
            if len(data)!=before.st_size or (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise RuntimeSpecError('runtime metadata changed')
            return RuntimeSpec.from_bytes(data)
        finally:os.close(fd)
    except (OSError,ValueError) as e:raise RuntimeSpecError('runtime metadata unavailable or invalid') from e
    finally:os.close(parent)
