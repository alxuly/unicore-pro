"""Experimental explicit-file snapshots and quarantine, never project writes.

Caller must authorize every selected path and trust this process/private output
parent. Path denial is NOT DLP. Snapshots are not atomic across files; checking a
preimage does not reserve it for a later write. No import/apply API exists.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile

class StagingError(ValueError):
    pass

@dataclass(frozen=True)
class Limits:
    count: int = 64
    per_file: int = 1024 * 1024
    total: int = 8 * 1024 * 1024
    depth: int = 16

@dataclass(frozen=True)
class Entry:
    path: str
    sha256: str
    size: int

@dataclass(frozen=True)
class Snapshot:
    root_identity: tuple
    entries: tuple

DENIED = {'.git', '.ssh', '.aws', '.azure', '.config', '.claude', '.codex',
          '.npmrc', '.netrc', 'credentials', 'credentials.json', 'id_rsa', 'id_ed25519'}
# getattr: the module must import on Windows (the native features themselves are POSIX-only).
DIR = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
FILE = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0)

def _limits(limits):
    if sys.platform != 'linux':
        raise StagingError('Experimental project staging is supported on Linux only')
    if type(limits) is not Limits or any(type(v) is not int or v <= 0 for v in vars(limits).values()):
        raise StagingError('invalid limits')

def _path(path, limits):
    if type(path) is not str or len(path) > 1024 or not re.fullmatch(r'[A-Za-z0-9_. /-]+', path):
        raise StagingError('invalid relative path')
    parts = path.split('/')
    if len(parts) > limits.depth or any(p in ('', '.', '..') or p != p.strip() for p in parts):
        raise StagingError('invalid components')
    for p in parts:
        low = p.lower()
        if low in DENIED or low == '.env' or low.startswith('.env.') or low.endswith(('.pem', '.key', '.p12', '.pfx')):
            raise StagingError('sensitive pathname')
    return parts

def _absolute_dir(path):
    path = os.fspath(path)
    if not os.path.isabs(path) or any(p in ('.', '..') for p in path.split('/')):
        raise StagingError('absolute unambiguous directory required')
    fd = os.open('/', DIR)
    try:
        for p in filter(None, path.split('/')):
            nxt = os.open(p, DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise

def _stamp(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_nlink, s.st_size, s.st_mtime_ns, s.st_ctime_ns)

def _open_file(root, parts):
    fd = os.dup(root)
    try:
        for p in parts[:-1]:
            nxt = os.open(p, DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return os.open(parts[-1], FILE, dir_fd=fd)
    finally:
        os.close(fd)

def _read(root, path, limits):
    parts = _path(path, limits)
    fd = _open_file(root, parts)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limits.per_file:
            raise StagingError('not a bounded singly-linked regular file')
        chunks, size = [], 0
        while True:
            block = os.read(fd, min(65536, limits.per_file + 1 - size))
            if not block:
                break
            size += len(block)
            if size > limits.per_file:
                raise StagingError('file limit')
            chunks.append(block)
        after = os.fstat(fd)
        check = _open_file(root, parts)
        try:
            current = os.fstat(check)
        finally:
            os.close(check)
        if _stamp(before) != _stamp(after) or _stamp(after) != _stamp(current) or size != before.st_size:
            raise StagingError('file changed during snapshot')
        data = b''.join(chunks)
        return Entry(path, hashlib.sha256(data).hexdigest(), size), data
    finally:
        os.close(fd)

def _selection(paths, limits):
    if type(paths) not in (list, tuple) or not 0 < len(paths) <= limits.count:
        raise StagingError('bounded explicit list required')
    for p in paths:
        _path(p, limits)
    if len({p.casefold() for p in paths}) != len(paths):
        raise StagingError('duplicate path')
    return tuple(paths)

def _outside_source(parent_fd, source_identity):
    """Check actual pinned ancestry, not textual path prefixes."""
    fd = os.dup(parent_fd)
    try:
        for _ in range(1024):
            st = os.fstat(fd)
            identity = (st.st_dev, st.st_ino)
            if identity == source_identity:
                raise StagingError('output parent is inside source tree')
            up = os.open('..', DIR, dir_fd=fd)
            ust = os.fstat(up)
            if identity == (ust.st_dev, ust.st_ino):
                os.close(up)
                return
            os.close(fd)
            fd = up
        raise StagingError('output ancestry limit')
    finally:
        os.close(fd)

def _bundle(parent, payloads, metadata, source_identity):
    # Parent is an owned private capability, not an untrusted workspace directory.
    pfd = _absolute_dir(parent)
    directory = None
    try:
        st = os.fstat(pfd)
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise StagingError('output parent must be owned and private')
        # Linux descriptor path avoids reopening a replaced ancestor of parent.
        _outside_source(pfd, source_identity)
        directory = tempfile.mkdtemp(prefix='quarantine-', dir='/proc/self/fd/%d' % pfd)
        for index, data in enumerate(payloads):
            with open(directory + '/%04d.blob' % index, 'xb') as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        with open(directory + '/manifest.json', 'x', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(metadata, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        fd = os.open(directory, DIR)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _outside_source(pfd, source_identity)
        # Detect parent-path replacement before handing out a usable path.
        chk = _absolute_dir(parent)
        try:
            s = os.fstat(chk)
            if (st.st_dev, st.st_ino) != (s.st_dev, s.st_ino):
                raise StagingError('output parent moved')
        finally:
            os.close(chk)
        return Path(parent) / os.path.basename(directory)
    except BaseException:
        if directory is not None:
            shutil.rmtree(directory)
        raise
    finally:
        os.close(pfd)

def stage_explicit(source_root, paths, fresh_private_parent, *, limits=Limits()):
    """Return (private bundle Path, immutable Snapshot); explicit authorization required."""
    _limits(limits)
    paths = _selection(paths, limits)
    fd = _absolute_dir(source_root)
    try:
        root = os.fstat(fd)
        entries, blobs, total = [], [], 0
        for path in paths:
            entry, data = _read(fd, path, limits)
            total += len(data)
            if total > limits.total:
                raise StagingError('total limit')
            entries.append(entry)
            blobs.append(data)
        snapshot = Snapshot((root.st_dev, root.st_ino), tuple(entries))
        bundle = _bundle(fresh_private_parent, blobs, {'kind':'snapshot', 'entries':[vars(e) for e in entries]}, snapshot.root_identity)
        return bundle, snapshot
    finally:
        os.close(fd)

def quarantine_proposal(source_root, manifest, outputs, fresh_private_parent, *, limits=Limits()):
    """Validate all selected preimages, quarantine replacement bytes. NEVER apply.

Manifest must come from the trusted host's stage_explicit, not from a worker.
Only replacements for selected existing files are supported, no creation/deletion.
"""
    _limits(limits)
    if type(manifest) is not Snapshot or type(manifest.entries) is not tuple:
        raise StagingError('trusted snapshot required')
    if any(type(e) is not Entry or type(e.size) is not int or not 0 <= e.size <= limits.per_file or
           type(e.sha256) is not str or not re.fullmatch('[0-9a-f]{64}', e.sha256) for e in manifest.entries):
        raise StagingError('invalid entries')
    paths = _selection(tuple(e.path for e in manifest.entries), limits)
    if type(outputs) is not dict or not 0 < len(outputs) <= limits.count:
        raise StagingError('bounded explicit output mapping required')
    copied = dict(outputs)
    if any(type(p) is not str or p not in paths or type(data) is not bytes or len(data) > limits.per_file
           for p, data in copied.items()) or sum(map(len, copied.values())) > limits.total:
        raise StagingError('invalid proposed output')
    fd = _absolute_dir(source_root)
    try:
        root = os.fstat(fd)
        if manifest.root_identity != (root.st_dev, root.st_ino):
            raise StagingError('different source root')
        total = 0
        for expected in manifest.entries:
            actual, _ = _read(fd, expected.path, limits)
            total += actual.size
            if actual != expected or total > limits.total:
                raise StagingError('preimage conflict')
        selected = sorted(copied)
        return _bundle(fresh_private_parent, [copied[p] for p in selected], {
            'kind':'proposal-only-not-applied',
            'entries':[{'path':p, 'sha256':hashlib.sha256(copied[p]).hexdigest(),
                        'size':len(copied[p]), 'preimage':next(e.sha256 for e in manifest.entries if e.path == p)} for p in selected]}, manifest.root_identity)
    finally:
        os.close(fd)
