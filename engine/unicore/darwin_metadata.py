"""Descriptor-bound APFS metadata evidence for ordinary project publication.

Only digests leave this module. Neither ACLs nor xattr values are supplied to
a child. The managed namespace and private-export ACL contracts are separate.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes as C
import errno
from functools import lru_cache
import hashlib
import os
import stat
import struct
import sys
from typing import NamedTuple

from .darwin_acl import _AttrList


class MetadataError(ValueError):
    pass


class Entry(NamedTuple):
    device: int
    inode: int
    mode: int
    owner: int
    group: int
    flags: int
    security: str

    def properties(self):
        return self[2:]


MAX_ATTRIBUTE_BYTES = 4 * 1024 * 1024
MAX_NAME_BYTES = 65536
MAX_PASS_BYTES = 64 * 1024 * 1024
_remaining = ContextVar('unicore_apfs_metadata_bytes', default=None)


@contextmanager
def bounded_reads():
    if _remaining.get() is not None:
        yield
        return
    token = _remaining.set(MAX_PASS_BYTES)
    try:
        yield
    finally:
        _remaining.reset(token)


def _charge(size):
    remaining = _remaining.get()
    if remaining is not None:
        if size > remaining:
            raise MetadataError('APFS metadata evidence exceeds the per-pass bound')
        _remaining.set(remaining - size)

# sys/stat.h: UF_NODUMP and UF_HIDDEN are retained hints. Mutability,
# compression, data protection, system and unrecognized flags are not hints.
SUPPORTED_FLAGS = 0x0001 | 0x8000


@lru_cache(maxsize=1)
def _lib():
    if sys.platform != 'darwin' or sys.byteorder != 'little' or C.sizeof(C.c_void_p) != 8 or C.sizeof(_AttrList) != 24:
        raise MetadataError('Unsupported native metadata ABI')
    lib = C.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    interfaces = {
        'fgetattrlist': (C.c_int, [C.c_int, C.POINTER(_AttrList), C.c_void_p, C.c_size_t, C.c_uint]),
        'fpathconf': (C.c_long, [C.c_int, C.c_int]),
        'filesec_init': (C.c_void_p, []),
        'filesec_free': (None, [C.c_void_p]),
        'fstatx_np': (C.c_int, [C.c_int, C.c_void_p, C.c_void_p]),
        'filesec_query_property': (C.c_int, [C.c_void_p, C.c_int, C.POINTER(C.c_int)]),
        'acl_get_fd_np': (C.c_void_p, [C.c_int, C.c_int]),
        'acl_free': (C.c_int, [C.c_void_p]),
        'flistxattr': (C.c_ssize_t, [C.c_int, C.c_void_p, C.c_size_t, C.c_int]),
        'fgetxattr': (C.c_ssize_t, [C.c_int, C.c_char_p, C.c_void_p, C.c_size_t, C.c_uint32, C.c_int]),
        'fclonefileat': (C.c_int, [C.c_int, C.c_int, C.c_char_p, C.c_uint32]),
        'renameatx_np': (C.c_int, [C.c_int, C.c_char_p, C.c_int, C.c_char_p, C.c_uint]),
    }
    for name, (result, args) in interfaces.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
    return lib


def _attributes(fd, common, volume=0):
    req = _AttrList(5, 0, common | 0x80000000, volume, 0, 0, 0)
    buf = C.create_string_buffer(8192)
    # FSOPT_REPORT_FULLSIZE | FSOPT_PACK_INVAL_ATTRS keeps absent fields
    # explicit. An omitted bit alone never establishes an absent ACL.
    if _lib().fgetattrlist(fd, C.byref(req), buf, len(buf), 12) != 0:
        raise MetadataError('Native filesystem metadata unavailable')
    size = struct.unpack_from('<I', buf)[0]
    if not 24 <= size <= len(buf):
        raise MetadataError('Invalid native metadata record length')
    return buf.raw[:size]


def _volume(fd):
    # SDK sys/attr.h: ATTR_VOL_INFO, MOUNTFLAGS, FSTYPENAME. ATTR_VOL_INFO
    # selects the volume group and is not returned as an attribute.
    raw = _attributes(fd, 0, 0x80104000)
    if len(raw) != 44 or struct.unpack_from('<5I', raw, 4) != (0x80000000, 0x104000, 0, 0, 0):
        raise MetadataError('Local APFS volume evidence unavailable')
    flags, offset, size = struct.unpack_from('<IiI', raw, 24)
    if not flags & 0x1000 or offset != 8 or size != 5 or raw[36:41] != b'apfs\0':
        raise MetadataError('Local APFS volume required')
    if _lib().fpathconf(fd, 13) != 1:  # _PC_EXTENDED_SECURITY_NP
        raise MetadataError('Filesystem does not attest extended security support')


def _has_acl(fd):
    # fstatx_np populates a filesec_t. Query the native property's *presence*
    # directly. The local Darwin LP64 SDK has a 144-byte struct stat; reserve
    # an aligned 512-byte output buffer, whose contents are otherwise unused.
    lib = _lib()
    security = lib.filesec_init()
    if not security:
        raise MetadataError('Cannot allocate native file security query')
    try:
        status = (C.c_uint64 * 64)()
        present = C.c_int()
        if lib.fstatx_np(fd, C.byref(status), security) != 0 or lib.filesec_query_property(security, 5, C.byref(present)) != 0:
            raise MetadataError('Native ACL presence query unavailable')
        return bool(present.value)
    finally:
        lib.filesec_free(security)


def _acl(fd):
    raw = _attributes(fd, 0x00400000)
    present = _has_acl(fd)
    layout = struct.unpack_from('<5I', raw, 4)
    if len(raw) == 32 and layout == (0x80000000, 0, 0, 0, 0) and struct.unpack_from('<iI', raw, 24) == (8, 0):
        # Corroborate the packed absent value on a proven extended-security
        # APFS fd with a second independent fd query. Other errors fail closed.
        C.set_errno(0)
        acl = _lib().acl_get_fd_np(fd, 0x100)
        error = C.get_errno()
        if acl:
            _lib().acl_free(acl)
        if present or acl or error != errno.ENOENT:
            raise MetadataError('Ambiguous native ACL evidence')
        return b'absent'
    if len(raw) < 76 or layout != (0x80400000, 0, 0, 0, 0):
        raise MetadataError('Invalid native ACL evidence')
    offset, size = struct.unpack_from('<iI', raw, 24)
    count = struct.unpack_from('<I', raw, 68)[0]
    # filesec can omit the convenience ACL property for an explicit empty
    # ACL. The kernel's complete filesec payload still positively attests it.
    if count not in (0, 0xffffffff) and not present:
        raise MetadataError('Ambiguous native ACL evidence')
    expected = 44 if count == 0xffffffff else 44 + 24 * count
    if offset != 8 or size != expected or len(raw) != 32 + size or struct.unpack_from('<I', raw, 32)[0] != 0x012cc16d:
        raise MetadataError('Invalid native ACL payload')
    return raw[32:]


def _xattrs(fd):
    lib = _lib()
    # XATTR_SHOWCOMPRESSION requests otherwise hidden compression attributes.
    options = 0x20
    size = lib.flistxattr(fd, None, 0, options)
    if not 0 <= size <= MAX_NAME_BYTES:
        raise MetadataError('Extended attribute names are unavailable or oversized')
    _charge(size)
    buf = C.create_string_buffer(max(1, size))
    if lib.flistxattr(fd, buf, size, options) != size:
        raise MetadataError('Extended attribute names changed')
    raw = buf.raw[:size]
    names = raw[:-1].split(b'\0') if raw else []
    if (raw and not raw.endswith(b'\0')) or len(names) > 256 or len(set(names)) != len(names):
        raise MetadataError('Invalid extended attribute list')
    total = 0
    result = hashlib.sha256()
    for name in sorted(names):
        if not name or len(name) > 127:
            raise MetadataError('Invalid extended attribute name')
        size = lib.fgetxattr(fd, name, None, 0, 0, options)
        if not 0 <= size <= MAX_ATTRIBUTE_BYTES - total:
            raise MetadataError('Extended attribute is unavailable or oversized')
        total += size
        _charge(size)
        data = C.create_string_buffer(max(1, size))
        if lib.fgetxattr(fd, name, data, size, 0, options) != size:
            raise MetadataError('Extended attribute changed')
        result.update(name + b'\0' + hashlib.sha256(data.raw[:size]).digest())
    return result.digest()


def entry(fd):
    before = os.fstat(fd)
    valid_type = stat.S_ISDIR(before.st_mode) or (stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
    if (not valid_type or before.st_uid != os.getuid() or before.st_gid != os.getegid()
            or before.st_mode & 0o7000 or before.st_flags & ~SUPPORTED_FLAGS):
        raise MetadataError('Unsupported file ownership, link count, flags or permissions')
    _volume(fd)
    acl = _acl(fd)
    security = hashlib.sha256(hashlib.sha256(acl).digest() + _xattrs(fd)).hexdigest()
    after = os.fstat(fd)
    if (before.st_ctime_ns, before.st_nlink, before.st_mode, before.st_flags) != (
            after.st_ctime_ns, after.st_nlink, after.st_mode, after.st_flags):
        raise MetadataError('Native file metadata changed while reading')
    return Entry(before.st_dev, before.st_ino, before.st_mode, before.st_uid, before.st_gid, before.st_flags, security)


def clone_at(source_fd, destination_fd, name):
    # CLONE_ACL. macOS can additionally inherit destination ACLs; callers
    # clone into a verified private staging directory and compare the result.
    if _lib().fclonefileat(source_fd, destination_fd, os.fsencode(name), 4) != 0:
        raise MetadataError('APFS metadata-preserving clone unavailable')


def rename_at(source_fd, source_name, target_fd, target_name, *, exchange=False):
    # RENAME_EXCL cannot overwrite a concurrent creation. RENAME_SWAP keeps
    # the displaced object private until its identity and bytes are verified.
    if _lib().renameatx_np(source_fd, os.fsencode(source_name), target_fd, os.fsencode(target_name),
                          2 if exchange else 4) != 0:
        raise MetadataError('Atomic APFS publication refused')
