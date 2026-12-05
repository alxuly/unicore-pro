"""Durable, at-most-one create attempt tracking, not exactly-once execution.

The daemon is trusted. Records contain runtime identity only, never credentials,
model prompts, tool inputs or project contents. Unknown create outcomes remain
uncertain until the named, labelled container can be found and removed.
"""
try:
    import fcntl
except ImportError:  # Windows: containers are POSIX-only; the module still imports
    fcntl = None
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

LABEL = 'org.unicore.attempt'
CID = re.compile(r'[a-f0-9]{64}')
NAME = re.compile(r'unicore-sdk-[a-f0-9-]{36}')
DIAGNOSTIC_ARGS = ['--output-format', 'stream-json', '--verbose', '--input-format',
    'stream-json', '--permission-prompt-tool=stdio', '--tools=', '--setting-sources=',
    '--permission-mode=default', '--restricted', '--strict-mcp-config', '--no-chrome',
    '--settings', '{"disableAllHooks":true}']


class LifecycleError(ValueError):
    pass


class AttemptStore:
    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute():
            raise LifecycleError('Absolute private state directory required')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = self.root.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise LifecycleError('State directory must be private and owned')

    def _path(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise LifecycleError('Invalid attempt identity')
        return self.root / (name + '.json')

    def read(self, name):
        path = self._path(name)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 16384:
                raise LifecycleError('Unsafe attempt record')
            data = json.load(stream)
        if (not isinstance(data,dict) or set(data) != {'version','name','socket','image','volume','phase','cid'}
            or data.get('name') != name or data.get('version') != 1
            or data.get('phase') not in ('intent','creating','created','start_requested','removing','retired')
            or (data.get('cid') is not None and (not isinstance(data['cid'],str) or not CID.fullmatch(data['cid'])))
            or not isinstance(data.get('socket'),str) or not data['socket'].startswith('unix:///')
            or not isinstance(data.get('image'),str) or not re.fullmatch(r'sha256:[a-f0-9]{64}',data['image'])
            or not isinstance(data.get('volume'),str) or not re.fullmatch(r'unicore-claude-[a-z0-9-]{1,64}',data['volume'])):
            raise LifecycleError('Invalid attempt record')
        return data

    def write(self, data):
        path = self._path(data['name'])
        tmp = self.root / ('.write-' + str(uuid.uuid4()))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(data, stream, allow_nan=False)
                stream.flush(); os.fsync(stream.fileno())
            os.replace(tmp, path)
            d = os.open(self.root, os.O_RDONLY)
            try: os.fsync(d)
            finally: os.close(d)
        finally:
            if tmp.exists(): tmp.unlink()

    def locked(self, name):
        return AttemptLock(self.root / (self._path(name).stem + '.lock'))

    def owner(self, name):
        return AttemptLock(self.root / (self._path(name).stem + '.owner'))

    def begin(self, name, socket, image, volume):
        with self.locked(name):
            if self._path(name).exists():
                raise LifecycleError('Attempt identity already used; create will not be retried')
            self.write(dict(version=1, name=name, socket=socket, image=image,
                            volume=volume, phase='intent', cid=None))


class AttemptLock:
    def __init__(self, path): self.path = path
    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        st = os.fstat(self.fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            os.close(self.fd); self.fd=None; raise LifecycleError('Unsafe attempt lock')
        # Never wait indefinitely on another surviving creator.
        try: fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd); self.fd=None; raise LifecycleError('Attempt is active or locked')
        return self
    def __exit__(self, *exc):
        if self.fd is not None: os.close(self.fd); self.fd=None


def client_env(spec):
    return {'HOME': os.environ.get('HOME', '/tmp'), 'PATH': '/usr/local/bin:/usr/bin:/bin',
            'DOCKER_CONFIG': spec['docker_config']}


def docker(spec, args, timeout=10):
    return subprocess.run([spec['docker'], '--host', spec['socket'], *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=timeout, env=client_env(spec))


def inspect_owned(spec, record):
    # Absence is proved by successful daemon listing, not by inspect error text.
    listing = docker(spec, ['container', 'ls', '--all', '--no-trunc', '--filter',
                           'name=^/' + record['name'] + '$', '--format', '{{.ID}}'])
    if listing.returncode != 0: raise LifecycleError('Daemon listing unavailable')
    ids = listing.stdout.decode('ascii').split()
    if not ids: return None
    if len(ids) != 1 or not CID.fullmatch(ids[0]): raise LifecycleError('Ambiguous container identity')
    result = docker(spec, ['inspect', ids[0]])
    if result.returncode != 0: raise LifecycleError('Container inspect unavailable')
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows) != 1: raise LifecycleError('Invalid container inspection')
    item = rows[0]
    if (item.get('Id') != ids[0] or item.get('Name') != '/' + record['name'] or
        item.get('Config', {}).get('Labels', {}).get(LABEL) != record['name'] or
        item.get('Image') != record['image'] or (record['cid'] and record['cid'] != ids[0])):
        raise LifecycleError('Container identity mismatch; refusing removal')
    return ids[0]


def create(spec, name, argv):
    """One create only; persist CID before returning it for docker start."""
    store = AttemptStore(spec['state_dir'])
    with store.locked(name):
        record = store.read(name)
        if record['phase'] != 'intent': raise LifecycleError('Create already attempted')
        if any(record[k] != spec[v] for k,v in [('socket','socket'),('image','image'),('volume','config_volume')]):
            raise LifecycleError('Runtime identity mismatch')
        record['phase'] = 'creating'; store.write(record)
        # This helper cannot issue a model prompt, even if its caller is faulty.
        if argv not in (['auth', 'status'], DIAGNOSTIC_ARGS):
            raise LifecycleError('Invalid native arguments')
        args = ['create', '--pull=never', '--name', name, '--label', LABEL+'='+name, '-i', '--read-only',
            '--cap-drop=ALL', '--security-opt=no-new-privileges', '--user', '1001:1001',
            '--pids-limit=64', '--memory=768m', '--cpus=1', '--init', '--network=none',
            '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=64m', '--tmpfs',
            '/home/unicore:rw,nosuid,nodev,size=32m,uid=1001,gid=1001', '--mount',
            'type=volume,src='+spec['config_volume']+',dst=/home/unicore/.claude',
            '--env', 'HOME=/home/unicore', '--env', 'CLAUDE_CONFIG_DIR=/home/unicore/.claude',
            '--env', 'DISABLE_AUTOUPDATER=1', '--env', 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1',
            '--env', 'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1', '--entrypoint',
            '/usr/local/bin/claude', spec['image'], *argv]
        result = docker(spec,args,25)
        cid = result.stdout.decode('ascii').strip()
        if result.returncode != 0 or not CID.fullmatch(cid):
            raise LifecycleError('Create outcome is uncertain; do not retry')
        record['cid'] = cid
        if inspect_owned(spec,record) != cid: raise LifecycleError('Created identity not verified')
        record['phase'] = 'created'; store.write(record)
        return cid


def mark_start(spec, name, cid):
    store=AttemptStore(spec['state_dir'])
    with store.locked(name):
        r=store.read(name)
        if r['phase'] != 'created' or r['cid'] != cid: raise LifecycleError('Start is not authorized')
        r['phase']='start_requested';store.write(r)


def reconcile(spec, name):
    store=AttemptStore(spec['state_dir'])
    try:
        with store.owner(name), store.locked(name):
            r=store.read(name)
            if (r['socket'],r['image'],r['volume']) != (spec['socket'],spec['image'],spec['config_volume']):
                raise LifecycleError('Runtime identity mismatch')
            if r['phase']=='retired': return True
            cid=inspect_owned(spec,r)
            if cid is None:
                # No create was issued while phase=intent. Otherwise an unknown
                # in-flight daemon create may still finish after this listing.
                if r['phase'] != 'intent' and not r['cid']: return False
            else:
                r['cid']=cid;r['phase']='removing';store.write(r)
                if docker(spec,['rm','--force',cid]).returncode != 0: return False
                if inspect_owned(spec,r) is not None: return False
            r['phase']='retired';store.write(r);return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def recover_all(spec):
    """Startup cleanup only, never task replay. Active owners remain untouched."""
    store=AttemptStore(spec['state_dir'])
    paths=sorted(store.root.glob('unicore-sdk-*.json'))
    if len(paths)>4096: raise LifecycleError('Recovery inventory limit exceeded')
    result=[]
    for path in paths:
        name=path.stem
        try:
            record=store.read(name)
            if (record['socket'],record['image'],record['volume']) != (spec['socket'],spec['image'],spec['config_volume']):
                result.append({'name':name,'status':'foreign-runtime-skipped'});continue
            clean=reconcile(spec,name)
            result.append({'name':name,'status':'retired' if clean else 'active-or-uncertain'})
        except (OSError,ValueError):
            result.append({'name':name,'status':'invalid-record-skipped'})
    return result


if __name__ == '__main__':
    try:
        line=sys.stdin.buffer.readline(65537)
        if len(line)>65536: raise LifecycleError('Frame too large')
        request=json.loads(line)
        cid=create(request['spec'],request['name'],request['argv'])
        mark_start(request['spec'],request['name'],cid)
        print(json.dumps({'cid':cid}),flush=True)
    except Exception:
        # Never persist or echo arbitrary native output or credential fields.
        print(json.dumps({'error':'create/start preparation failed'}));sys.exit(1)
