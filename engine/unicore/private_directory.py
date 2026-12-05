"""Atomic private directory creation; no post-open ACL mutation or directory cleanup."""
from . import platform_compat
import ctypes,os,subprocess,sys,unicodedata
from pathlib import Path

class PrivateDirectoryError(ValueError):pass
ERROR='Создание личной папки не подтверждено. Папка могла остаться; автоматического повтора нет.'
CREATE_TIMEOUT=8
# Public SDK mkdirx_np/filesec types, checked against the native C/ctypes oracle.
# No plaintext is passed. Only this isolated child changes its own cwd.
# The child is a separate program (python -I -S): it sees the standard library only, none of this package's modules.
_CHILD=r'''import ctypes,errno,os,sys,unicodedata
status='error';security=acl=None
try:
 fd=int(sys.argv[1]);name=sys.argv[2]
 if (not name or name in ('.','..') or '/' in name or len(name.encode('utf-8'))>255
     or any(unicodedata.category(c).startswith('C') for c in name)):raise ValueError()
 if sys.platform!='darwin' or sys.byteorder!='little' or ctypes.sizeof(ctypes.c_void_p)!=8:raise ValueError()
 lib=ctypes.CDLL('/usr/lib/libSystem.B.dylib',use_errno=True)
 lib.filesec_init.argtypes=[];lib.filesec_init.restype=ctypes.c_void_p
 lib.filesec_free.argtypes=[ctypes.c_void_p];lib.filesec_free.restype=None
 lib.filesec_set_property.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_void_p];lib.filesec_set_property.restype=ctypes.c_int
 lib.acl_init.argtypes=[ctypes.c_int];lib.acl_init.restype=ctypes.c_void_p
 lib.acl_free.argtypes=[ctypes.c_void_p];lib.acl_free.restype=ctypes.c_int
 lib.mkdirx_np.argtypes=[ctypes.c_char_p,ctypes.c_void_p];lib.mkdirx_np.restype=ctypes.c_int
 security=lib.filesec_init();acl=lib.acl_init(0)
 if not security or not acl:raise ValueError()
 uid=ctypes.c_uint32(os.getuid());gid=ctypes.c_uint32(os.getgid());mode=ctypes.c_uint16(0o700);pointer=ctypes.c_void_p(acl)
 for prop,value in ((1,uid),(2,gid),(4,mode),(5,pointer)):
  if lib.filesec_set_property(security,prop,ctypes.byref(value))!=0:raise ValueError()
 os.fchdir(fd);ctypes.set_errno(0);rc=lib.mkdirx_np(name.encode('utf-8'),security);err=ctypes.get_errno()
 status='created' if rc==0 else 'exists' if rc==-1 and err==errno.EEXIST else 'error'
except BaseException:status='error'
finally:
 if security:lib.filesec_free(security)
 if acl and lib.acl_free(acl)!=0:status='error'
print(status)
raise SystemExit(0 if status=='created' else 2 if status=='exists' else 3)
'''

def create_private_directory(parent_fd,name):
    """Create one basename. Existing entries are never changed, initialized or removed."""
    if (type(name) is not str or not name or name in ('.','..') or '/' in name or len(name.encode('utf-8'))>255
            or any(unicodedata.category(c).startswith('C') for c in name)):
        raise PrivateDirectoryError(ERROR)
    if sys.platform!='darwin':
        os.mkdir(name,0o700,dir_fd=parent_fd);return
    if sys.byteorder!='little' or ctypes.sizeof(ctypes.c_void_p)!=8 or not sys.executable or not Path(sys.executable).is_absolute():
        raise PrivateDirectoryError(ERROR)
    try:
        result=subprocess.run([sys.executable,'-I','-S','-B','-c',_CHILD,str(parent_fd),name],
            shell=False,env={'LC_ALL':'C'},close_fds=True,pass_fds=(parent_fd,),stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=CREATE_TIMEOUT)
    except (OSError,subprocess.SubprocessError):
        # subprocess.run kills and reaps on timeout; never retry the mkdir.
        raise PrivateDirectoryError(ERROR) from None
    if result.returncode==0 and result.stdout==b'created\n':return
    if result.returncode==2 and result.stdout==b'exists\n':raise FileExistsError()
    raise PrivateDirectoryError(ERROR)
