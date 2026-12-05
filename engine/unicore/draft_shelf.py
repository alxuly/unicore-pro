"""Explicit local draft copies, not a queue or a prompt source."""
from . import platform_compat
from contextlib import contextmanager
from dataclasses import dataclass,field
from datetime import datetime,timezone
import hashlib,json,os,re,unicodedata,uuid
from .drafts import DraftStore,_id
from .dialogue_export import _private,_initialize_created_file

MAX_ENTRIES=8
MAX_TEXT=32768
MAX_TOTAL=262144
MAX_FILE=1600000
ERROR='Копии черновиков недоступны или изменились. Обновите просмотр; запись могла завершиться. Автоматического повтора нет.'
class ShelfError(ValueError):pass

def _fail():raise ShelfError(ERROR)
def _text(value):
    if type(value) is not str or len(value)>MAX_TEXT or len(value.encode('utf-8'))>MAX_TEXT or any((unicodedata.category(c).startswith('C') and c not in '\n\t') or unicodedata.category(c) in ('Zl','Zp') for c in value):_fail()
    return value

@contextmanager
def bounded_sqlite(db):
    """Caller owns captured SessionStore RLock; nested scopes restore exactly."""
    previous=db.execute('PRAGMA busy_timeout').fetchone()[0]
    try:
        db.execute('PRAGMA busy_timeout='+str(min(200,max(0,int(previous)))))
        yield
    finally:db.execute('PRAGMA busy_timeout='+str(int(previous)))

def _pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result:_fail()
        result[key]=value
    return result

def _fp(st):return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_mode,st.st_nlink)
@dataclass(frozen=True)
class ShelfEntry:
    id:str
    created_at:str
    text:str=field(repr=False)
@dataclass(frozen=True)
class ShelfSnapshot:
    entries:tuple
    revision:int
    fingerprint:object
    _owner:object=field(repr=False,compare=False)

class Shelf:
    def __init__(self,draftstore):
        if type(draftstore) is not DraftStore or draftstore.office_binding is not None:_fail()
        self.draft=draftstore;self.store=draftstore.store;self.sid=draftstore.sid;self.project=draftstore.project
        self.guard=draftstore.guard;self.store_lock=self.store._lock;self.store_path=self.store.path
        self.dbidentity=draftstore.dbidentity;self.directory=draftstore.directory;self.identity=draftstore.identity
        self.lockidentity=draftstore.lockidentity;self.fd=draftstore.fd;self.lockfd=draftstore.lockfd;self.key=draftstore.key
        self.dbpath=draftstore.dbpath;self.binding=tuple(draftstore.binding);self.name=self.key+'.shelf.json';self.token=object()
        self.view()
    def _check(self):
        d=self.draft
        if (d.guard is not self.guard or self.store._lock is not self.store_lock or self.store.path!=self.store_path or d.store is not self.store or d.sid!=self.sid or d.project!=self.project or d.dbidentity!=self.dbidentity or d.directory!=self.directory or d.identity!=self.identity or d.lockidentity!=self.lockidentity or d.fd!=self.fd or d.lockfd!=self.lockfd or d.key!=self.key or d.dbpath!=self.dbpath or tuple(d.binding)!=self.binding or d.office_binding is not None or getattr(self.store,'_opened_identity',None)!=self.dbidentity):_fail()
        d.verify()
    @contextmanager
    def _guard(self):
        d=self.draft;locked=False
        if not self.guard.acquire(blocking=False):_fail()
        try:
            if not self.store_lock.acquire(blocking=False):_fail()
            locked=True
            with bounded_sqlite(self.store._db):
                self._check();yield;self._check()
        except Exception:raise ShelfError(ERROR) from None
        finally:
            if locked:self.store_lock.release()
            self.guard.release()
    def _read(self):
        try:fd=os.open(self.name,os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK|platform_compat.O_CLOEXEC,dir_fd=self.fd)
        except FileNotFoundError:return ShelfSnapshot((),0,None,self.token)
        try:
            st=_private(fd,False)
            if st.st_size>MAX_FILE:_fail()
            raw=bytearray()
            while len(raw)<=MAX_FILE:
                part=os.read(fd,min(65536,MAX_FILE+1-len(raw)))
                if not part:break
                raw.extend(part)
            if len(raw)>MAX_FILE or len(raw)!=st.st_size or _fp(os.fstat(fd))!=_fp(st) or _fp(os.stat(self.name,dir_fd=self.fd,follow_symlinks=False))!=_fp(st):_fail()
        finally:os.close(fd)
        value=json.loads(raw.decode('utf-8'),object_pairs_hook=_pairs)
        if type(value) is not dict or set(value)!={'version','key','revision','entries'} or type(value['version']) is not int or value['version']!=1 or type(value['key']) is not str or value['key']!=self.key or type(value['revision']) is not int or not 1<=value['revision']<2**63 or type(value['entries']) is not list or len(value['entries'])>MAX_ENTRIES:_fail()
        entries=[];ids=set();total=0
        for item in value['entries']:
            if type(item) is not dict or set(item)!={'id','created_at','text'}:_fail()
            ident=item['id'];stamp=item['created_at']
            if type(ident) is not str or not re.fullmatch('[0-9a-f]{32}',ident) or ident in ids or type(stamp) is not str or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z',stamp):_fail()
            parsed=datetime.strptime(stamp,'%Y-%m-%dT%H:%M:%SZ')
            if parsed.strftime('%Y-%m-%dT%H:%M:%SZ')!=stamp:_fail()
            text=_text(item['text']);total+=len(text.encode('utf-8'));ids.add(ident);entries.append(ShelfEntry(ident,stamp,text))
        if total>MAX_TOTAL:_fail()
        return ShelfSnapshot(tuple(entries),value['revision'],(_fp(st),hashlib.sha256(raw).hexdigest()),self.token)
    def _cas(self,snapshot):
        if type(snapshot) is not ShelfSnapshot or snapshot._owner is not self.token:_fail()
        current=self._read()
        if current!=snapshot:_fail()
        return current
    def view(self):
        with self._guard():return self._read()
    def verify(self,snapshot):
        with self._guard():self._cas(snapshot)
        return True
    def save(self,text,snapshot):
        with self._guard():
            current=self._cas(snapshot);_text(text)
            if not text or len(current.entries)>=MAX_ENTRIES or sum(len(e.text.encode('utf-8')) for e in current.entries)+len(text.encode('utf-8'))>MAX_TOTAL:_fail()
            entry=ShelfEntry(uuid.uuid4().hex,datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),text)
            return self._write(current.entries+(entry,),current)
    def delete(self,entry_id,snapshot):
        with self._guard():
            current=self._cas(snapshot)
            if type(entry_id) is not str or not any(e.id==entry_id for e in current.entries):_fail()
            return self._write(tuple(e for e in current.entries if e.id!=entry_id),current)
    def _write(self,entries,snapshot):
        revision=snapshot.revision+1
        if revision>=2**63:_fail()
        value={'version':1,'key':self.key,'revision':revision,'entries':[{'id':e.id,'created_at':e.created_at,'text':e.text} for e in entries]}
        raw=json.dumps(value,ensure_ascii=True,separators=(',',':')).encode('ascii')
        if len(raw)>MAX_FILE:_fail()
        temp='.'+self.key+'.shelf.'+uuid.uuid4().hex+'.tmp';fd=None;identity=None
        try:
            fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,0o600,dir_fd=self.fd)
            identity=_id(fd);_initialize_created_file(fd);offset=0
            while offset<len(raw):
                written=os.write(fd,raw[offset:offset+65536])
                if written<=0:_fail()
                offset+=written
            os.fsync(fd);_private(fd,False);self._check();self._cas(snapshot)
            if _id(fd)!=identity or _fp(os.stat(temp,dir_fd=self.fd,follow_symlinks=False))!=_fp(os.fstat(fd)):_fail()
            os.replace(temp,self.name,src_dir_fd=self.fd,dst_dir_fd=self.fd);temp=None
            os.fsync(self.fd);self._check();result=self._read()
            if result.revision!=revision or result.entries!=entries or result.fingerprint[1]!=hashlib.sha256(raw).hexdigest():_fail()
            return result
        finally:
            if fd is not None:os.close(fd)
            if temp is not None and identity is not None:
                try:
                    info=os.stat(temp,dir_fd=self.fd,follow_symlinks=False)
                    if (info.st_dev,info.st_ino)==identity:os.unlink(temp,dir_fd=self.fd)
                except OSError:pass
