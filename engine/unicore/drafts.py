"""Private bounded editor sidecar. Never a prompt source or replay authority."""
from . import platform_compat
import hashlib,json,os,stat,threading,unicodedata,uuid
from pathlib import Path
from .dialogue_export import _private,_system_alias,_initialize_created_file
from .private_directory import create_private_directory

MAX_TEXT=262144
MAX_FILE=3200000
ERROR='Черновик не сохранён: хранилище недоступно или изменилось. Текст остаётся в этом окне.'
WARNING='Черновик хранится локально открытым текстом, без шифрования и удаления секретов. Модели он автоматически не отправляется.'
class DraftError(ValueError):pass

def text_ok(text):
    if type(text) is not str or len(text)>MAX_TEXT or len(text.encode('utf-8'))>MAX_TEXT or any(unicodedata.category(c).startswith('C') and c not in '\n\t' for c in text):raise DraftError(ERROR)
    return text

def _pairs(pairs):
    obj={}
    for k,v in pairs:
        if k in obj:raise DraftError(ERROR)
        obj[k]=v
    return obj

def _dir(path):
    fd=os.open('/',os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            nxt=os.open(part,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=fd);os.close(fd);fd=nxt
        return fd
    except BaseException:os.close(fd);raise

def _id(fd):
    st=os.fstat(fd);return st.st_dev,st.st_ino

class DraftStore:
    def __init__(self,store,sid,project,*,office_binding=None):
        if platform_compat.IS_WINDOWS:
            self._init_windows(store,sid,project,office_binding);return
        import fcntl
        self.guard=threading.RLock();self.fd=self.lockfd=None;self.closed=False
        self.store,self.sid,self.project=store,sid,project
        self.office_binding=office_binding
        self.dbpath=_system_alias(Path(store.path).absolute());self.directory=self.dbpath.parent/'drafts'
        try:
            db=os.stat(self.dbpath,follow_symlinks=False)
            if not stat.S_ISREG(db.st_mode) or db.st_nlink!=1 or db.st_uid!=platform_compat.getuid():raise DraftError(ERROR)
            self.dbidentity=getattr(store,'_opened_identity',None)
            if type(self.dbidentity) is not tuple or self.dbidentity!=(db.st_dev,db.st_ino):raise DraftError(ERROR)
            self.binding=[str(self.dbpath),db.st_dev,db.st_ino,project,sid]
            if office_binding is not None:
                from .office_drafts import OfficeDraftBinding
                if type(office_binding) is not OfficeDraftBinding:raise DraftError(ERROR)
                office_binding.check(store,sid,project)
                self.binding.append({'office':office_binding.key})
            self.key=hashlib.sha256(json.dumps(self.binding,separators=(',',':')).encode()).hexdigest()
            self.name=self.key+'.json';self.lockname=self.key+'.lock'
            self._source()
            parent=_dir(self.directory.parent)
            try:
                try:create_private_directory(parent,'drafts')
                except FileExistsError:pass
                self.fd=os.open('drafts',os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=parent)
                _private(self.fd,True);os.fsync(self.fd);os.fsync(parent)
            finally:os.close(parent)
            self.identity=_id(self.fd)
            flags=os.O_RDWR|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC|platform_compat.O_NONBLOCK
            try:self.lockfd=os.open(self.lockname,flags|os.O_CREAT|os.O_EXCL,0o600,dir_fd=self.fd)
            except FileExistsError:self.lockfd=os.open(self.lockname,flags,dir_fd=self.fd)
            else:_initialize_created_file(self.lockfd);os.fsync(self.fd)
            _private(self.lockfd,False);fcntl.flock(self.lockfd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.lockidentity=_id(self.lockfd)
            self.data=self._read() or {'version':1,'binding':self.binding,'revision':0,'editor':'','pending':None}
            self.expected=self._fingerprint()
            self._check()
        except BaseException:
            self.close();raise DraftError(ERROR) from None
    def _source(self):
        if self.office_binding is not None:
            self.office_binding.check(self.store,self.sid,self.project);return
        from .managed_workspace import scope_for
        st=os.stat(self.dbpath,follow_symlinks=False)
        if (st.st_dev,st.st_ino)!=self.dbidentity or st.st_nlink!=1 or not stat.S_ISREG(st.st_mode) or scope_for(Path(self.project)) is not None:raise DraftError(ERROR)
        with self.store._lock:
            row=self.store._db.execute('SELECT root,parent_id,agent FROM v2_sessions WHERE id=?',(self.sid,)).fetchone()
        if row is None or row['root']!=self.project or row['parent_id'] is not None or row['agent']!='Alpha':raise DraftError(ERROR)
    # --- Windows: no directory descriptors; the same store by path, locked with msvcrt (platform_compat.lock).
    def _init_windows(self,store,sid,project,office_binding):
        self.guard=threading.RLock();self.fd=self.lockfd=None;self.closed=False;self.windows=True
        self.store,self.sid,self.project=store,sid,project
        self.office_binding=office_binding
        self.dbpath=_system_alias(Path(store.path).absolute());self.directory=self.dbpath.parent/'drafts'
        try:
            db=os.stat(self.dbpath,follow_symlinks=False)
            if not stat.S_ISREG(db.st_mode) or platform_compat.is_link_like(self.dbpath):raise DraftError(ERROR)
            self.dbidentity=getattr(store,'_opened_identity',None)
            if type(self.dbidentity) is not tuple or self.dbidentity!=(db.st_dev,db.st_ino):raise DraftError(ERROR)
            self.binding=[str(self.dbpath),db.st_dev,db.st_ino,project,sid]
            if office_binding is not None:
                from .office_drafts import OfficeDraftBinding
                if type(office_binding) is not OfficeDraftBinding:raise DraftError(ERROR)
                office_binding.check(store,sid,project)
                self.binding.append({'office':office_binding.key})
            self.key=hashlib.sha256(json.dumps(self.binding,separators=(',',':')).encode()).hexdigest()
            self.name=self.key+'.json';self.lockname=self.key+'.lock'
            self._source()
            if platform_compat.is_link_like(self.directory.parent):raise DraftError(ERROR)
            try:self.directory.mkdir(mode=0o700)
            except FileExistsError:pass
            self._windows_directory()
            self.identity=self._windows_id(self.directory)
            lock=self.directory/self.lockname
            if platform_compat.is_link_like(lock):raise DraftError(ERROR)
            self.lockfd=os.open(str(lock),os.O_RDWR|os.O_CREAT|platform_compat.O_BINARY,0o600)
            if os.fstat(self.lockfd).st_size==0:os.write(self.lockfd,b'0')
            platform_compat.lock(self.lockfd,blocking=False)   # a second window on the same session gets RAM only
            self.lockidentity=_id(self.lockfd)
            self.data=self._read() or {'version':1,'binding':self.binding,'revision':0,'editor':'','pending':None}
            self.expected=self._fingerprint()
            self._check()
        except BaseException:
            self.close();raise DraftError(ERROR) from None
    @staticmethod
    def _windows_id(path):
        st=os.stat(path,follow_symlinks=False);return st.st_dev,st.st_ino
    def _windows_directory(self):
        info=os.lstat(self.directory)
        if not stat.S_ISDIR(info.st_mode) or platform_compat.is_link_like(self.directory):raise DraftError(ERROR)
    def _windows_file(self,name):
        path=self.directory/name
        if platform_compat.is_link_like(path):raise DraftError(ERROR)
        return path
    def _check(self):
        if getattr(self,'windows',False):
            if self.closed:raise DraftError(ERROR)
            self._source();self._windows_directory()
            if self._windows_id(self.directory)!=self.identity:raise DraftError(ERROR)
            if self._windows_id(self._windows_file(self.lockname))!=self.lockidentity:raise DraftError(ERROR)
            return
        if self.closed:raise DraftError(ERROR)
        self._source();fd=_dir(self.directory)
        try:
            if _id(fd)!=self.identity:raise DraftError(ERROR)
            _private(fd,True)
            st=os.stat(self.lockname,dir_fd=fd,follow_symlinks=False)
            if (st.st_dev,st.st_ino)!=self.lockidentity:raise DraftError(ERROR)
            _private(self.lockfd,False)
        finally:os.close(fd)
    def _raw(self):
        if getattr(self,'windows',False):
            path=self._windows_file(self.name)
            try:fd=os.open(str(path),os.O_RDONLY|platform_compat.O_BINARY)
            except FileNotFoundError:return None
            try:
                info=os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size>MAX_FILE:raise DraftError(ERROR)
                data=b''
                while len(data)<=MAX_FILE:
                    chunk=os.read(fd,min(65536,MAX_FILE+1-len(data)))
                    if not chunk:break
                    data+=chunk
                if len(data)>MAX_FILE:raise DraftError(ERROR)
                return data
            finally:os.close(fd)
        try:fd=os.open(self.name,os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK|platform_compat.O_CLOEXEC,dir_fd=self.fd)
        except FileNotFoundError:return None
        try:
            info=_private(fd,False)
            if info.st_size>MAX_FILE:raise DraftError(ERROR)
            data=b''
            while len(data)<=MAX_FILE:
                chunk=os.read(fd,min(65536,MAX_FILE+1-len(data)))
                if not chunk:break
                data+=chunk
            if len(data)>MAX_FILE:raise DraftError(ERROR)
            return data
        finally:os.close(fd)
    def _fingerprint(self):
        raw=self._raw();return hashlib.sha256(raw).hexdigest() if raw is not None else None
    def _read(self):
        raw=self._raw()
        if raw is None:return None
        value=json.loads(raw.decode('utf-8'),object_pairs_hook=_pairs)
        if type(value) is not dict or set(value)!={'version','binding','revision','editor','pending'} or value['version']!=1 or value['binding']!=self.binding or type(value['revision']) is not int or not 0<=value['revision']<2**63:raise DraftError(ERROR)
        text_ok(value['editor']);pending=value['pending']
        if pending is not None:
            if type(pending) is not dict or set(pending)!={'id','text'} or type(pending['id']) is not str or len(pending['id'])!=32 or any(c not in '0123456789abcdef' for c in pending['id']):raise DraftError(ERROR)
            text_ok(pending['text'])
        return value
    def verify(self):
        with self.guard:
            self._check()
            if self._fingerprint()!=self.expected:raise DraftError(ERROR)
    def clear(self):
        """Remove the saved draft file. Best-effort and never raises: «Убрать копию» must always unstick the UI,
        even when antivirus briefly holds the file or the directory handle changed. Leaves the store ready for the
        next autosave (expected re-synced to «no file»)."""
        with self.guard:
            try:
                if getattr(self,'windows',False):
                    try:os.unlink(str(self._windows_file(self.name)))
                    except FileNotFoundError:pass
                else:
                    try:os.unlink(self.name,dir_fd=self.fd)
                    except FileNotFoundError:pass
            except OSError:
                pass
            revision=self.data['revision']+1 if isinstance(getattr(self,'data',None),dict) and isinstance(self.data.get('revision'),int) else 0
            self.data={'version':1,'binding':self.binding,'revision':revision,'editor':'','pending':None}
            self.expected=None

    def write(self,editor,pending):
        if getattr(self,'windows',False):
            return self._write_windows(editor,pending)
        with self.guard:
            temp=None;fd=None;identity=None
            try:
                self._check()
                if self._fingerprint()!=self.expected:raise DraftError(ERROR)
                value={'version':1,'binding':self.binding,'revision':self.data['revision']+1,'editor':text_ok(editor),'pending':pending}
                if pending is not None:
                    if type(pending) is not dict or set(pending)!={'id','text'} or type(pending['id']) is not str or len(pending['id'])!=32 or any(c not in '0123456789abcdef' for c in pending['id']):raise DraftError(ERROR)
                    text_ok(pending['text'])
                raw=json.dumps(value,ensure_ascii=True,separators=(',',':')).encode()
                if len(raw)>MAX_FILE:raise DraftError(ERROR)
                temp='.'+self.key+'.'+uuid.uuid4().hex+'.tmp'
                fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,0o600,dir_fd=self.fd)
                identity=_id(fd);_initialize_created_file(fd);offset=0
                while offset<len(raw):
                    n=os.write(fd,raw[offset:])
                    if n<=0:raise OSError()
                    offset+=n
                os.fsync(fd);_private(fd,False);self._check()
                if self._fingerprint()!=self.expected:raise DraftError(ERROR)
                os.replace(temp,self.name,src_dir_fd=self.fd,dst_dir_fd=self.fd);temp=None
                os.fsync(self.fd);self._check()
                if self._raw()!=raw:raise DraftError(ERROR)
                self.expected=hashlib.sha256(raw).hexdigest();self.data=value
            except BaseException:
                raise DraftError(ERROR) from None
            finally:
                if fd is not None:os.close(fd)
                if temp is not None:
                    try:
                        current=os.stat(temp,dir_fd=self.fd,follow_symlinks=False)
                        if identity==(current.st_dev,current.st_ino):os.unlink(temp,dir_fd=self.fd)
                    except OSError:pass
    def _write_windows(self,editor,pending):
        with self.guard:
            temp=None
            try:
                self._check()
                if self._fingerprint()!=self.expected:raise DraftError(ERROR)
                value={'version':1,'binding':self.binding,'revision':self.data['revision']+1,'editor':text_ok(editor),'pending':pending}
                if pending is not None:
                    if type(pending) is not dict or set(pending)!={'id','text'} or type(pending['id']) is not str or len(pending['id'])!=32 or any(c not in '0123456789abcdef' for c in pending['id']):raise DraftError(ERROR)
                    text_ok(pending['text'])
                raw=json.dumps(value,ensure_ascii=True,separators=(',',':')).encode()
                if len(raw)>MAX_FILE:raise DraftError(ERROR)
                temp=self.directory/('.'+self.key+'.'+uuid.uuid4().hex+'.tmp')
                fd=os.open(str(temp),os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_BINARY,0o600)
                try:
                    offset=0
                    while offset<len(raw):
                        n=os.write(fd,raw[offset:])
                        if n<=0:raise OSError()
                        offset+=n
                    os.fsync(fd)
                finally:os.close(fd)
                self._check()
                if self._fingerprint()!=self.expected:raise DraftError(ERROR)
                os.replace(str(temp),str(self._windows_file(self.name)));temp=None
                if self._raw()!=raw:raise DraftError(ERROR)
                self.expected=hashlib.sha256(raw).hexdigest();self.data=value
            except BaseException:
                raise DraftError(ERROR) from None
            finally:
                if temp is not None:
                    try:os.unlink(str(temp))
                    except OSError:pass
    def close(self):
        if getattr(self,'windows',False) and self.lockfd is not None and not self.closed:
            try:platform_compat.unlock(self.lockfd)
            except OSError:pass
        with self.guard:
            self.closed=True
            if self.lockfd is not None:os.close(self.lockfd);self.lockfd=None
            if self.fd is not None:os.close(self.fd);self.fd=None
