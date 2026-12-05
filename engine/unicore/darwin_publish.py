"""Publish verified ordinary APFS project changes through held directory fds."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import uuid

from . import darwin_metadata as native
from .darwin_acl import initialize_fresh_file_acl, verify_zero_acl
from .private_directory import create_private_directory

def _directory_flags():
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _read_flags():
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _identity(info):
    return info.st_dev, info.st_ino


def _check_named(parent, name, fd):
    if _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _identity(os.fstat(fd)):
        raise native.MetadataError('Publication path changed identity')


def open_directory(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise native.MetadataError('Canonical project directory required')
    fd = os.open(path.anchor, _directory_flags())
    try:
        for part in path.parts[1:]:
            child = os.open(part, _directory_flags(), dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def directory_entry(root, relative):
    fd = open_directory(root)
    try:
        for part in Path(relative).parts:
            child = os.open(part, _directory_flags(), dir_fd=fd)
            os.close(fd)
            fd = child
        return native.entry(fd)
    finally:
        os.close(fd)


@contextmanager
def _bound_parent(root, relative, directories, create=False):
    """Reopen every component from the root and bind its identity and ACL."""
    fd = open_directory(root)
    key = ''
    try:
        if native.entry(fd) != directories[key]:
            raise native.MetadataError('Publication root metadata changed')
        for part in Path(relative).parts:
            key = key + '/' + part if key else part
            if create and key not in directories:
                create_private_directory(fd, part)
                child = os.open(part, _directory_flags(), dir_fd=fd)
                try:
                    verify_zero_acl(child)
                    proof = native.entry(child)
                    if proof.device != directories[''].device or stat.S_IMODE(proof.mode) != 0o700:
                        raise native.MetadataError('New directory is not private on the project volume')
                    directories[key] = proof
                    os.fsync(fd)
                except BaseException:
                    os.close(child)
                    raise
            else:
                child = os.open(part, _directory_flags(), dir_fd=fd)
            os.close(fd)
            fd = child
            if native.entry(fd) != directories[key]:
                raise native.MetadataError('Publication directory metadata changed')
        yield fd
    finally:
        os.close(fd)


def _file_matches(fd, proof, data):
    if native.entry(fd) != proof or os.fstat(fd).st_size != len(data):
        raise native.MetadataError('File metadata changed before publication')
    expected = hashlib.sha256(data).digest()
    count = 0
    actual = hashlib.sha256()
    while count < len(data):
        chunk = os.pread(fd, min(131072, len(data) - count), count)
        if not chunk:
            break
        actual.update(chunk)
        count += len(chunk)
    if count != len(data) or actual.digest() != expected or native.entry(fd) != proof:
        raise native.MetadataError('File contents changed before publication')


def _write(fd, data):
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise native.MetadataError('Incomplete APFS staging write')
        view = view[written:]
    os.fsync(fd)


def _one(root, name, before, after, proofs, root_fd, stage, stage_fd):
    relative, _, leaf = name.rpartition('/')
    slot = 'content-' + uuid.uuid4().hex
    files = proofs['files']
    expected = files.get(name)
    with _bound_parent(root, relative, proofs['directories'], create=after is not None) as directory:
        old_fd = new_fd = None
        prepared = False
        switched = False
        try:
            if expected is not None:
                old_fd = os.open(leaf, _read_flags(), dir_fd=directory)
                _file_matches(old_fd, expected, before[1])
            if after is not None:
                mode, data = after
                if expected is None:
                    new_fd = os.open(slot, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=stage_fd)
                    prepared = True
                    initialize_fresh_file_acl(new_fd)
                    os.fchmod(new_fd, mode)
                    proof = native.entry(new_fd)
                    if stat.S_IMODE(proof.mode) not in (0o600, 0o700):
                        raise native.MetadataError('New project file is not private')
                else:
                    native.clone_at(old_fd, stage_fd, slot)
                    new_fd = os.open(slot, _read_flags(), dir_fd=stage_fd)
                    prepared = True
                    proof = native.entry(new_fd)
                    if proof.properties() != expected.properties() or stat.S_IMODE(proof.mode) != mode:
                        raise native.MetadataError('APFS clone did not retain exact file metadata')
                    # An owner-readable, non-writable source remains unchanged.
                    # Only its private staged clone temporarily gains write access.
                    if not mode & 0o200:
                        os.fchmod(new_fd, mode | 0o200)
                    writer = os.open(slot, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=stage_fd)
                    try:
                        _check_named(stage_fd, slot, new_fd)
                        if _identity(os.fstat(writer)) != _identity(os.fstat(new_fd)):
                            raise native.MetadataError('Staged file changed identity')
                        _write(writer, data)
                        if not mode & 0o200:
                            os.fchmod(writer, mode)
                            os.fsync(writer)
                    finally:
                        os.close(writer)
                if expected is None:
                    _write(new_fd, data)
                _file_matches(new_fd, proof, data)
            # A disjoint directory may have been substituted while staging.
            with _bound_parent(root, relative, proofs['directories']) as check:
                if _identity(os.fstat(check)) != _identity(os.fstat(directory)):
                    raise native.MetadataError('Publication parent was replaced')
            _check_named(root_fd, stage, stage_fd)
            if old_fd is not None:
                _check_named(directory, leaf, old_fd)
                _file_matches(old_fd, expected, before[1])
            if new_fd is not None:
                _check_named(stage_fd, slot, new_fd)
            if after is None:
                native.rename_at(directory, leaf, stage_fd, slot)
            else:
                native.rename_at(stage_fd, slot, directory, leaf, exchange=old_fd is not None)
            switched = True
            if old_fd is not None:
                # The actual displaced inode, not just the pre-syscall name,
                # must match. Retain an unexpected object inside private stage.
                _check_named(stage_fd, slot, old_fd)
                _file_matches(old_fd, expected, before[1])
            if new_fd is not None:
                _check_named(directory, leaf, new_fd)
                _file_matches(new_fd, proof, after[1])
                files[name] = proof
            else:
                try:
                    os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise native.MetadataError('Deleted file destination changed before verification')
                del files[name]
            with _bound_parent(root, relative, proofs['directories']):
                _check_named(root_fd, stage, stage_fd)
                os.fsync(directory)
                if old_fd is not None:
                    _check_named(stage_fd, slot, old_fd)
                    os.unlink(slot, dir_fd=stage_fd)
                os.fsync(stage_fd)
        finally:
            # Before publication only discard our own prepared inode. After a
            # swap failure the private stage may contain somebody else's bytes.
            try:
                if prepared and not switched and new_fd is not None:
                    try:
                        _check_named(stage_fd, slot, new_fd)
                    except (FileNotFoundError, native.MetadataError):
                        pass
                    else:
                        os.unlink(slot, dir_fd=stage_fd)
            finally:
                if new_fd is not None:
                    os.close(new_fd)
                if old_fd is not None:
                    os.close(old_fd)


def publish(root, before, after, original, git_directory):
    changed = [n for n in sorted(set(before) | set(after)) if before.get(n) != after.get(n)]
    proofs = {key: value.copy() if isinstance(value, dict) else value for key, value in original.items()}
    if not changed:
        return proofs
    stage = '.unicore-publish-' + uuid.uuid4().hex
    # Displaced bytes after an uncertain outcome belong in Git's private
    # metadata, outside project enumeration and future snapshot delegation.
    root_fd = open_directory(git_directory)
    try:
        owner = native.entry(root_fd)
        if owner.device != proofs['directories'][''].device or owner.mode & 0o022:
            raise native.MetadataError('Cannot stage on the same private project volume')
        # APFS may apply an inheritable ACL on clone. Nobody else can read
        # cloned bytes before we prove equivalence inside this private stage.
        create_private_directory(root_fd, stage)
        stage_fd = os.open(stage, _directory_flags(), dir_fd=root_fd)
        try:
            verify_zero_acl(stage_fd)
            if stat.S_IMODE(os.fstat(stage_fd).st_mode) != 0o700 or os.fstat(stage_fd).st_uid != os.getuid():
                raise native.MetadataError('Cannot verify APFS publication staging')
            for name in changed:
                _one(root, name, before.get(name), after.get(name), proofs, root_fd, stage, stage_fd)
        except Exception as exc:
            if os.listdir(stage_fd):
                raise native.MetadataError('Inspect retained private Git staging directory ' + stage) from exc
            raise
        finally:
            try:
                if not os.listdir(stage_fd):
                    _check_named(root_fd, stage, stage_fd)
                    os.rmdir(stage, dir_fd=root_fd)
                    os.fsync(root_fd)
            finally:
                os.close(stage_fd)
    finally:
        os.close(root_fd)
    return proofs
