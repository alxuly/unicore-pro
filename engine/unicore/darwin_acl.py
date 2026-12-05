"""Narrow SDK-verified fd evidence for newly owned managed namespace roots.

No ACL absence inference from NULL, errno, filesystem names or omitted fields.
"""
import ctypes
import struct
import sys

class ACLProofError(ValueError):
    pass


def decode_zero_acl(raw):
    if not isinstance(raw,bytes) or len(raw)<32 or len(raw)>65536:
        raise ACLProofError('Managed namespace ACL evidence is invalid')
    length,common,volume,directory,file,fork=struct.unpack_from('<6I',raw)
    if length!=76 or length>len(raw) or common!=0x80400000 or any((volume,directory,file,fork)):
        raise ACLProofError('Managed namespace explicit ACL evidence is unavailable')
    relative,size=struct.unpack_from('<iI',raw,24)
    start=24+relative
    if relative!=8 or size!=44 or start+size!=length:
        raise ACLProofError('Managed namespace ACL reference is invalid')
    payload=raw[start:start+size]
    magic=struct.unpack_from('<I',payload)[0]
    count,flags=struct.unpack_from('<II',payload,36)
    if magic!=0x012cc16d or count!=0 or flags!=0 or any(payload[4:36]):
        raise ACLProofError('Managed namespace requires explicit zero-entry zero-flag ACL')
    return True


class _AttrList(ctypes.Structure):
    _fields_=[('bitmapcount',ctypes.c_uint16),('reserved',ctypes.c_uint16),
              ('common',ctypes.c_uint32),('volume',ctypes.c_uint32),
              ('directory',ctypes.c_uint32),('file',ctypes.c_uint32),('fork',ctypes.c_uint32)]


def _library():
    if sys.platform!='darwin' or sys.byteorder!='little' or ctypes.sizeof(ctypes.c_void_p)!=8 or ctypes.sizeof(_AttrList)!=24:
        raise ACLProofError('Managed namespace native ACL verification is unavailable')
    try:
        lib=ctypes.CDLL('/usr/lib/libSystem.B.dylib',use_errno=True)
        lib.fgetattrlist.argtypes=[ctypes.c_int,ctypes.POINTER(_AttrList),ctypes.c_void_p,ctypes.c_size_t,ctypes.c_uint]
        lib.fgetattrlist.restype=ctypes.c_int
        lib.acl_init.argtypes=[ctypes.c_int];lib.acl_init.restype=ctypes.c_void_p
        lib.acl_set_fd_np.argtypes=[ctypes.c_int,ctypes.c_void_p,ctypes.c_int];lib.acl_set_fd_np.restype=ctypes.c_int
        lib.acl_free.argtypes=[ctypes.c_void_p];lib.acl_free.restype=ctypes.c_int
        return lib
    except (OSError,AttributeError):
        raise ACLProofError('Managed namespace native ACL verification is unavailable') from None


def verify_zero_acl(fd):
    lib=_library();request=_AttrList(5,0,0x80400000,0,0,0,0)
    buffer=ctypes.create_string_buffer(65536)
    if lib.fgetattrlist(fd,ctypes.byref(request),buffer,len(buffer),4)!=0:
        raise ACLProofError('Managed namespace ACL query failed')
    return decode_zero_acl(buffer.raw)


def initialize_fresh_root_acl(fd):
    """Caller must exclusively create and retain an empty owned directory fd."""
    import os,stat
    info=os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o700 or info.st_uid!=os.getuid() or info.st_gid!=os.getegid() or getattr(info,'st_flags',0) or os.listdir(fd):
        raise ACLProofError('Managed ACL initialization requires a fresh empty owned root')
    lib=_library();acl=lib.acl_init(0)
    if not acl:raise ACLProofError('Managed namespace ACL allocation failed')
    try:
        if lib.acl_set_fd_np(fd,acl,0x100)!=0:raise ACLProofError('Managed namespace ACL initialization failed')
    finally:
        if lib.acl_free(acl)!=0:raise ACLProofError('Managed namespace ACL release failed')
    verify_zero_acl(fd)


def initialize_fresh_file_acl(fd):
    """Only an O_EXCL-created retained empty private file may be passed here."""
    import os,stat
    info=os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o600
            or info.st_uid!=os.getuid() or info.st_gid!=os.getegid()
            or info.st_nlink!=1 or info.st_size!=0 or getattr(info,'st_flags',0)):
        raise ACLProofError('ACL initialization requires a fresh empty owned private file')
    lib=_library();acl=lib.acl_init(0)
    if not acl:raise ACLProofError('Private file ACL allocation failed')
    try:
        if lib.acl_set_fd_np(fd,acl,0x100)!=0:raise ACLProofError('Private file ACL initialization failed')
    finally:
        if lib.acl_free(acl)!=0:raise ACLProofError('Private file ACL release failed')
    verify_zero_acl(fd)
    os.fsync(fd) # ACL metadata must be durable before any plaintext is written.
    verify_zero_acl(fd)
