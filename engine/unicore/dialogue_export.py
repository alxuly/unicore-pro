"""Bounded local TXT export, never a provider call or tool permission."""
from . import platform_compat
from dataclasses import dataclass
from pathlib import Path
import ctypes,hashlib,json,os,platform,stat,sys,unicodedata,weakref
from .context_import import _system_alias

ERROR='Экспорт недоступен или изменился. Ничего не отправлено модели.'
DEST_ERROR='Нужен новый .txt файл в существующем личном каталоге без ссылок и общего доступа; приватность должна быть проверяемой.'
WRITE_ERROR='Запись не завершена. Новый файл мог остаться неполным; автоматического повтора нет.'
WARNING='Текст может содержать секреты, пути, ранее включённый импорт и цитаты tool/system. Автоматического удаления секретов нет. Это локальная текстовая копия, не backup, разрешение или точный prompt.'
MAX_ROWS,MAX_MESSAGES,MAX_BODY,MAX_INPUT,MAX_OUTPUT=2000,200,65536,1048576,262144
_ISSUED=weakref.WeakSet()
class ExportError(ValueError):pass
@dataclass(frozen=True,eq=False)
class ExportSnapshot:
    text:str
    sha256:str
    count:int
    omitted:int
    agent:object
    store:object
    sid:str
    project:str
    proof:str
@dataclass(frozen=True)
class Destination:
    path:str
    parent_identity:tuple
    new_parent:bool=False
def _hash(raw):return hashlib.sha256(raw).hexdigest()
def _object(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ExportError('Экспорт отказан: неоднозначные поля записи.')
        result[key]=value
    return result
def _text(value):
    if type(value) is not str:raise ExportError(ERROR)
    value=value.replace('\r\n','\n')
    if any(unicodedata.category(c).startswith('C') and c not in '\n\t' for c in value):
        raise ExportError('Экспорт отказан: управляющие или скрытые форматирующие символы.')
    value.encode('utf-8',errors='strict')
    return value
def _snapshot(agent,sid,project):
    from .managed_workspace import scope_for
    if agent.session_id!=sid or agent._managed_layout is not None or scope_for(Path(project)) is not None:raise ExportError(ERROR)
    store=agent.store
    with store._lock:
        row=store._db.execute('SELECT root,parent_id,status,CASE WHEN length(CAST(profile AS BLOB))<=16384 THEN profile END AS profile FROM v2_sessions WHERE id=?',(sid,)).fetchone()
        if row is None or row['root']!=project or row['profile'] is None or row['parent_id'] is not None or row['status'] not in ('pending','completed','failed','cancelled','limited'):raise ExportError(ERROR)
        if store._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND state IN ('prepared','started') LIMIT 1",(sid,)).fetchone():raise ExportError('Сначала разберите незавершённые действия в /recover.')
        rows=store._db.execute('''WITH bounded AS (SELECT seq,body FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT ?),
          classified AS (SELECT seq,body,CASE WHEN length(CAST(body AS BLOB))>? THEN 'invalid'
          WHEN NOT json_valid(body) THEN 'invalid' WHEN json_type(body)!='object' THEN 'invalid'
          WHEN (SELECT count(*) FROM json_each(body) WHERE key='role')!=1 THEN 'invalid'
          ELSE CASE json_extract(body,'$.role') WHEN 'user' THEN 'user' WHEN 'assistant' THEN 'assistant'
          WHEN 'system' THEN 'excluded' WHEN 'tool' THEN 'excluded' ELSE 'invalid' END END AS role FROM bounded)
          SELECT seq,role,CASE WHEN role IN ('user','assistant') THEN body END AS body FROM classified ORDER BY seq''',(sid,MAX_ROWS+1,MAX_BODY))
        selected=[];omitted=0;size=0;proof=[]
        for ordinal,item in enumerate(rows,1):
            if ordinal>MAX_ROWS:raise ExportError('Диалог превышает лимит экспорта; частичный файл не создаётся.')
            role,body=item['role'],item['body'];proof.append([item['seq'],role,body])
            if role=='invalid':raise ExportError('Экспорт отказан: повреждённая, неоднозначная или слишком большая запись.')
            if role=='excluded':omitted+=1;continue
            size+=len(body.encode('utf-8'))
            if size>MAX_INPUT:raise ExportError('Диалог превышает лимит экспорта.')
            message=json.loads(body,object_pairs_hook=_object)
            content=message.get('content')
            if role=='assistant' and content is None:omitted+=1;continue
            content=_text(content)
            if not content:omitted+=1;continue
            selected.append((role,content))
            if len(selected)>MAX_MESSAGES:raise ExportError('Диалог превышает лимит экспорта.')
        if not selected:raise ExportError('Нет сохранённых user/assistant текстов для экспорта.')
        parts=['[unicore] Сохранённые user/assistant тексты',WARNING,
               'Исключено служебных/пустых записей: '+str(omitted)+'. Другие поля не выгружаются.',
               'Строки содержимого помечены > ; CRLF преобразованы в LF. Ничего не запускается.']
        for index,(role,content) in enumerate(selected,1):
            parts.append('=== '+role+' '+str(index)+' ===\n'+'\n'.join('> '+line for line in content.split('\n')))
        text='\n\n'.join(parts)+'\n'
        if len(text.encode())>MAX_OUTPUT:raise ExportError('Диалог превышает лимит экспорта.')
        digest=_hash(json.dumps([list(row),proof],ensure_ascii=False,separators=(',',':')).encode())
    if agent.store is not store or agent.session_id!=sid:raise ExportError(ERROR)
    return text,len(selected),omitted,digest
def prepare_export(agent,*,session_id,project):
    if not agent._autonomy_gate.acquire(blocking=False):raise ExportError(ERROR)
    try:
        store=agent.store;text,count,omitted,proof=_snapshot(agent,session_id,project)
        if agent.store is not store:raise ExportError(ERROR)
        result=ExportSnapshot(text,_hash(text.encode()),count,omitted,agent,store,session_id,project,proof)
        _ISSUED.add(result);return result
    finally:agent._autonomy_gate.release()

def valid_snapshot(value,agent):
    return type(value) is ExportSnapshot and value in _ISSUED and value.agent is agent and type(value.text) is str and _hash(value.text.encode())==value.sha256

def revoke_export(snapshot):
    if type(snapshot) is ExportSnapshot:_ISSUED.discard(snapshot)

def public_error(exc):
    allowed={ERROR,DEST_ERROR,WRITE_ERROR,'Создание личной папки не подтверждено. Папка могла остаться; автоматического повтора нет.','Запись не завершена. Созданная личная папка могла остаться; автоматического повтора нет.','Файл уже существует; перезапись запрещена. Выберите новое имя.',
             'Нет сохранённых user/assistant текстов для экспорта.','Диалог превышает лимит экспорта.',
             'Диалог превышает лимит экспорта; частичный файл не создаётся.',
             'Экспорт отказан: повреждённая, неоднозначная или слишком большая запись.',
             'Экспорт отказан: неоднозначные поля записи.','Экспорт отказан: управляющие или скрытые форматирующие символы.',
             'Сначала разберите незавершённые действия в /recover.','Диалог изменился. Откройте новый предпросмотр; запись не выполнена.',
             'Каталог изменился. Откройте новый предпросмотр.'}
    return str(exc) if type(exc) is ExportError and str(exc) in allowed else ERROR

def _linux_local_filesystem(fd):
    # Linux LP64 statfs ABI only; fail closed on other ABIs/filesystems.
    if platform.machine() not in ('x86_64','aarch64') or ctypes.sizeof(ctypes.c_long)!=8:raise ExportError(DEST_ERROR)
    class StatFS(ctypes.Structure):
        _fields_=[('kind',ctypes.c_long),('block_size',ctypes.c_long),
                  ('counts',ctypes.c_ulong*5),('fsid',ctypes.c_int*2),
                  ('name_len',ctypes.c_long),('fragment_size',ctypes.c_long),
                  ('flags',ctypes.c_long),('spare',ctypes.c_long*4)]
    value=StatFS();call=ctypes.CDLL(None,use_errno=True).fstatfs
    call.argtypes=[ctypes.c_int,ctypes.POINTER(StatFS)];call.restype=ctypes.c_int
    if call(fd,ctypes.byref(value))!=0:raise ExportError(DEST_ERROR)
    # tmpfs, ext[234], XFS and btrfs: local Linux POSIX ACL contract.
    if value.kind not in (0x01021994,0xEF53,0x58465342,0x9123683E):raise ExportError(DEST_ERROR)

def _private(fd,directory):
    info=os.fstat(fd)
    if (not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or info.st_uid!=platform_compat.getuid() or stat.S_IMODE(info.st_mode)!=(0o700 if directory else 0o600)
        or (not directory and info.st_nlink!=1)):raise ExportError(DEST_ERROR)
    if sys.platform=='linux':
        _linux_local_filesystem(fd)
        names=os.listxattr(fd) # Errors are not evidence that ACLs are absent.
        if any('acl' in name.lower() for name in names):raise ExportError(DEST_ERROR)
    elif sys.platform=='darwin':
        from .darwin_acl import verify_zero_acl
        verify_zero_acl(fd) # read-only: never alter an existing directory ACL
    else:raise ExportError(DEST_ERROR)
    return info
def _initialize_created_file(fd):
    # Only the descriptor returned by O_CREAT|O_EXCL is permitted here.
    if sys.platform=='darwin':
        from .darwin_acl import initialize_fresh_file_acl
        initialize_fresh_file_acl(fd)
    return _private(fd,False)

def _ancestor(path):
    # No privacy claim for this directory: plaintext goes only in its fresh private child.
    if not path.is_absolute():raise ExportError(DEST_ERROR)
    flags=os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC
    fd=os.open('/',flags)
    try:
        for name in path.parts[1:]:
            nxt=os.open(name,flags,dir_fd=fd);os.close(fd);fd=nxt
        info=os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=platform_compat.getuid() or info.st_mode&0o022:raise ExportError(DEST_ERROR)
        return fd
    except BaseException:os.close(fd);raise

def _path(value):
    if type(value) is not str or len(value)>4096 or any(unicodedata.category(c).startswith('C') for c in value):raise ExportError(DEST_ERROR)
    path=Path(value).expanduser()
    if not path.is_absolute() or '..' in path.parts or path.suffix!='.txt':raise ExportError(DEST_ERROR)
    return _system_alias(path)
def _identity(fd):
    info=os.fstat(fd);return (info.st_dev,info.st_ino)
def _parent(path):
    if not all(hasattr(os,n) for n in ('O_DIRECTORY','O_NOFOLLOW','O_CLOEXEC')):raise ExportError(DEST_ERROR)
    flags=os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC;fd=os.open('/',flags)
    try:
        for name in path.parts[1:-1]:
            nxt=os.open(name,flags,dir_fd=fd);os.close(fd);fd=nxt
        _private(fd,True);return fd
    except BaseException:os.close(fd);raise
def _windows_directory(path):
    """Windows: an existing real directory (no junction/symlink); its (st_dev, st_ino) is the identity."""
    info=os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or platform_compat.is_link_like(path):raise ExportError(DEST_ERROR)
    return (info.st_dev,info.st_ino)

def _windows_prepare(value,new_parent):
    path=_path(value)
    from .managed_workspace import scope_for
    if scope_for(path.parent) is not None:raise ExportError(DEST_ERROR)
    if type(new_parent) is not bool:raise ExportError(DEST_ERROR)
    identity=_windows_directory(path.parent.parent if new_parent else path.parent)
    leaf=path.parent if new_parent else path
    if os.path.lexists(leaf):raise ExportError('Файл уже существует; перезапись запрещена. Выберите новое имя.')
    return Destination(str(path),identity,new_parent)

def _windows_save(raw,destination):
    """Windows: the same new-file-only write by path. Privacy rests on the user profile folder plus a best-effort
    icacls restriction of a new folder (platform_compat.restrict_to_user); no POSIX mode or ACL proof there."""
    path=_path(destination.path);created=False;directory_created=False
    try:
        if destination.new_parent:
            if _windows_directory(path.parent.parent)!=destination.parent_identity:raise ExportError(DEST_ERROR)
            os.mkdir(path.parent);directory_created=True
            platform_compat.restrict_to_user(path.parent)
            _windows_directory(path.parent)
        elif _windows_directory(path.parent)!=destination.parent_identity:raise ExportError(DEST_ERROR)
        fd=os.open(str(path),os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_BINARY,0o600);created=True
        try:
            offset=0
            while offset<len(raw):
                count=os.write(fd,raw[offset:])
                if count<=0:raise OSError('short write')
                offset+=count
            os.fsync(fd);info=os.fstat(fd)
        finally:os.close(fd)
        if info.st_size!=len(raw) or platform_compat.is_link_like(path):raise ExportError(WRITE_ERROR)
        return str(path)
    except BaseException as exc:
        if directory_created and not isinstance(exc,(KeyboardInterrupt,SystemExit)):
            raise ExportError('Запись не завершена. Созданная личная папка могла остаться; автоматического повтора нет.') from None
        if isinstance(exc,(ExportError,KeyboardInterrupt,SystemExit)):raise
        raise ExportError(WRITE_ERROR if created else DEST_ERROR) from None

def prepare_destination(value,*,new_parent=False):
    if platform_compat.IS_WINDOWS:
        try:return _windows_prepare(value,new_parent)
        except ExportError:raise
        except Exception:raise ExportError(DEST_ERROR) from None
    fd=None
    try:
        path=_path(value)
        from .managed_workspace import scope_for
        if scope_for(path.parent) is not None:raise ExportError(DEST_ERROR)
        if type(new_parent) is not bool:raise ExportError(DEST_ERROR)
        fd=_ancestor(path.parent.parent) if new_parent else _parent(path)
        leaf=path.parent.name if new_parent else path.name
        try:os.stat(leaf,dir_fd=fd,follow_symlinks=False)
        except FileNotFoundError:pass
        else:raise ExportError('Файл уже существует; перезапись запрещена. Выберите новое имя.')
        return Destination(str(path),_identity(fd),new_parent)
    except ExportError:raise
    except Exception:raise ExportError(DEST_ERROR) from None
    finally:
        if fd is not None:os.close(fd)
def save_export(agent,snapshot,destination):
    if type(snapshot) is not ExportSnapshot or snapshot not in _ISSUED or snapshot.agent is not agent or type(destination) is not Destination:raise ExportError(ERROR)
    _ISSUED.discard(snapshot) # one consent attempt; failures require fresh preview
    if not agent._autonomy_gate.acquire(blocking=False):raise ExportError(ERROR)
    parent=fd=ancestor=None;created=False;identity=None;path=None;directory_created=False;directory_identity=None
    try:
        if agent.store is not snapshot.store or agent.session_id!=snapshot.sid:raise ExportError(ERROR)
        current=_snapshot(agent,snapshot.sid,snapshot.project)
        if current[3]!=snapshot.proof or current[0]!=snapshot.text or _hash(snapshot.text.encode())!=snapshot.sha256:
            raise ExportError('Диалог изменился. Откройте новый предпросмотр; запись не выполнена.')
        target=prepare_destination(destination.path,new_parent=destination.new_parent)
        if target!=destination:raise ExportError('Каталог изменился. Откройте новый предпросмотр.')
        if platform_compat.IS_WINDOWS:
            raw=snapshot.text.encode()
            return {'path':_windows_save(raw,destination),'sha256':snapshot.sha256,'bytes':len(raw)}
        path=_path(target.path)
        if destination.new_parent:
            ancestor=_ancestor(path.parent.parent)
            if _identity(ancestor)!=destination.parent_identity:raise ExportError(DEST_ERROR)
            from .private_directory import create_private_directory
            try:create_private_directory(ancestor,path.parent.name)
            except FileExistsError:raise
            except Exception:raise ExportError('Создание личной папки не подтверждено. Папка могла остаться; автоматического повтора нет.') from None
            directory_created=True
            info=os.stat(path.parent.name,dir_fd=ancestor,follow_symlinks=False)
            directory_identity=(info.st_dev,info.st_ino)
            parent=os.open(path.parent.name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=ancestor)
            if _identity(parent)!=directory_identity:raise ExportError(DEST_ERROR)
            _private(parent,True);os.fsync(parent);os.fsync(ancestor)
            check=_ancestor(path.parent.parent)
            try:
                if _identity(check)!=destination.parent_identity:raise ExportError(DEST_ERROR)
            finally:os.close(check)
        else:
            parent=_parent(path)
            if _identity(parent)!=destination.parent_identity:raise ExportError(DEST_ERROR)
        fd=os.open(path.name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,0o600,dir_fd=parent)
        created=True;identity=_identity(fd);_initialize_created_file(fd)
        raw=snapshot.text.encode();offset=0
        while offset<len(raw):
            count=os.write(fd,raw[offset:])
            if count<=0:raise OSError('short write')
            offset+=count
        os.fsync(fd);info=_private(fd,False)
        if info.st_size!=len(raw):raise OSError('size changed')
        check=_parent(path)
        try:
            if _identity(check)!=(directory_identity if destination.new_parent else destination.parent_identity):raise ExportError(WRITE_ERROR)
            final=os.stat(path.name,dir_fd=check,follow_symlinks=False)
            if (final.st_dev,final.st_ino)!=identity:raise ExportError(WRITE_ERROR)
            os.fsync(check)
        finally:os.close(check)
        if destination.new_parent:
            check=_ancestor(path.parent.parent)
            try:
                if _identity(check)!=destination.parent_identity:raise ExportError(WRITE_ERROR)
                os.fsync(check)
            finally:os.close(check)
        return {'path':str(path),'sha256':snapshot.sha256,'bytes':len(raw)}
    except BaseException as exc:
        if created and parent is not None and identity is not None and path is not None:
            try:
                now=os.stat(path.name,dir_fd=parent,follow_symlinks=False)
                if (now.st_dev,now.st_ino)==identity:os.unlink(path.name,dir_fd=parent)
            except OSError:pass
        # Never remove a directory: post-mkdir observation is not creation-identity proof.
        if directory_created and not isinstance(exc,(KeyboardInterrupt,SystemExit)):
            raise ExportError('Запись не завершена. Созданная личная папка могла остаться; автоматического повтора нет.') from None
        if isinstance(exc,(ExportError,KeyboardInterrupt,SystemExit)):raise
        raise ExportError(WRITE_ERROR if created else DEST_ERROR) from None
    finally:
        if fd is not None:os.close(fd)
        if parent is not None:os.close(parent)
        if ancestor is not None:os.close(ancestor)
        agent._autonomy_gate.release()
