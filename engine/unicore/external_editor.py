"""Explicit local foreground program handoff, not a sandbox or prompt source."""
from . import platform_compat
import asyncio,os,stat,uuid,unicodedata,sys
from dataclasses import dataclass
from pathlib import Path
from .drafts import _dir,_id,text_ok
from .dialogue_export import _private,_initialize_created_file,_system_alias
from .private_directory import create_private_directory
ERROR='Внешний редактор: операция не подтверждена. Исходный черновик сохранён; внешняя копия могла остаться.'
WARNING='Выбранная программа работает с вашими обычными правами: это не sandbox. Она может создавать копии, использовать плагины и сеть. Передаётся только текущий ввод. После выхода требуется отдельное Применить; отправки модели нет.'
class EditorError(ValueError):pass

VIM_OPTIONS=('-u','NONE','-U','NONE','-i','NONE','-n','--noplugin','--cmd',
    'set nomodeline modelines=0 nomodelineexpr nobackup nowritebackup backupcopy=yes noundofile noswapfile encoding=utf-8 fileencodings=utf-8')
@dataclass(frozen=True)
class EditorCommand:
    preset:str
    argv:tuple[str,...]

def editor_command(program,path,preset):
    if type(preset) is not str:raise EditorError(ERROR)
    if preset=='generic':return EditorCommand(preset,(program,str(path)))
    if preset=='vim-macos' and sys.platform=='darwin' and program=='/usr/bin/vim':
        return EditorCommand(preset,(program,*VIM_OPTIONS,str(path)))
    raise EditorError('Этот preset доступен только для явно выбранного /usr/bin/vim на Mac. Автоматической замены режима нет.')

def executable(value):
    if type(value) is not str or not value or not Path(value).is_absolute() or len(value.encode('utf-8'))>4096 or any(unicodedata.category(c).startswith('C') or unicodedata.category(c) in ('Zl','Zp') for c in value):raise EditorError(ERROR)
    path=_system_alias(Path(value));parent=_dir(path.parent)
    try:
        fd=os.open(path.name,os.O_RDONLY|platform_compat.O_NONBLOCK|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=parent)
        try:
            st=os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid not in (0,platform_compat.getuid()) or st.st_mode&0o022 or not st.st_mode&0o111:raise EditorError(ERROR)
            identity=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        finally:os.close(fd)
    finally:os.close(parent)
    return str(path),identity

class Handoff:
    def __init__(self,store,program,original,*,preset='generic'):
        self.store=store;self.program,self.program_identity=executable(program);self.original=text_ok(original)
        self.name='editor-'+uuid.uuid4().hex;self.path=store.directory/self.name/'draft.txt'
        if len(str(self.path).encode('utf-8'))>4096 or any(unicodedata.category(c).startswith('C') or unicodedata.category(c) in ('Zl','Zp') for c in str(self.path)):raise EditorError(ERROR)
        self.command=editor_command(self.program,self.path,preset)
        self.fd=None;self.original_inode=None;self.directory_identity=None;self.process=None
    def check(self):
        self.store.verify()
        if executable(self.program)!=(self.program,self.program_identity):raise EditorError(ERROR)
        if self.fd is not None:
            fd=_dir(self.path.parent)
            try:
                if _id(fd)!=self.directory_identity:raise EditorError(ERROR)
                _private(fd,True)
            finally:os.close(fd)
    def prepare(self):
        self.check();create_private_directory(self.store.fd,self.name)
        self.fd=os.open(self.name,os.O_RDONLY|platform_compat.O_DIRECTORY|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,dir_fd=self.store.fd)
        _private(self.fd,True);self.directory_identity=_id(self.fd);self.check()
        fd=os.open('draft.txt',os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW|platform_compat.O_CLOEXEC,0o600,dir_fd=self.fd)
        try:
            self.original_inode=_id(fd);_initialize_created_file(fd)
            data=self.original.encode('utf-8');offset=0
            while offset<len(data):
                written=os.write(fd,data[offset:])
                if written<=0:raise EditorError(ERROR)
                offset+=written
            os.fsync(fd)
        finally:os.close(fd)
        os.fsync(self.fd);os.fsync(self.store.fd);self.check()
    def read(self):
        self.check();fd=os.open('draft.txt',os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK|platform_compat.O_CLOEXEC,dir_fd=self.fd)
        try:
            before=_private(fd,False)
            if before.st_size>262144:raise EditorError(ERROR)
            raw=b''
            while len(raw)<=262144:
                chunk=os.read(fd,min(65536,262145-len(raw)))
                if not chunk:break
                raw+=chunk
            after=_private(fd,False);entry=os.stat('draft.txt',dir_fd=self.fd,follow_symlinks=False)
            fields=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
            if len(raw)>262144 or fields(before)!=fields(after) or fields(after)!=fields(entry):raise EditorError(ERROR)
            result=text_ok(raw.decode('utf-8'));self.check();return result
        finally:os.close(fd)
    async def run(self):
        self.check()
        env={'HOME':str(self.path.parent),'XDG_CONFIG_HOME':str(self.path.parent),'XDG_CACHE_HOME':str(self.path.parent),'LC_ALL':'C'}
        term=os.environ.get('TERM','')
        if term and len(term)<128 and all(c.isalnum() or c in '-_.' for c in term):env['TERM']=term
        try:
            spawn=asyncio.create_task(asyncio.create_subprocess_exec(*self.command.argv,cwd=str(self.path.parent),env=env,close_fds=True))
            cancelled=False
            while True:
                try:
                    self.process=await asyncio.shield(spawn);break
                except asyncio.CancelledError:
                    if spawn.cancelled():raise
                    cancelled=True
            if cancelled:raise asyncio.CancelledError()
            return await self.process.wait()
        finally:
            if self.process is not None and self.process.returncode is None:
                try:self.process.terminate()
                except ProcessLookupError:pass
                try:await asyncio.wait_for(asyncio.shield(self.process.wait()),2)
                except (asyncio.TimeoutError,asyncio.CancelledError):
                    try:self.process.kill()
                    except ProcessLookupError:pass
                    reaped=asyncio.create_task(self.process.wait())
                    while True:
                        try:await asyncio.shield(reaped);break
                        except asyncio.CancelledError:continue
    def close(self):
        # Never recursively remove a directory or editor-created replacement/backups.
        if self.fd is not None:
            try:
                st=os.stat('draft.txt',dir_fd=self.fd,follow_symlinks=False)
                if self.original_inode==(st.st_dev,st.st_ino):os.unlink('draft.txt',dir_fd=self.fd)
            except OSError:pass
            finally:os.close(self.fd);self.fd=None
