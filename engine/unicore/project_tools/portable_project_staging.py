"""Descriptor-only staging for Linux/macOS file tools; review-only, no apply.

Separate from the earlier Linux-only helper. Reuses its bounded no-follow reads.
Private output-parent must remain host-controlled. Failed partial artifacts are
retained, never recursively deleted via a possibly replaced pathname.
"""
import json
import os
from pathlib import Path
import stat
import sys
import uuid
from unicore.native_project_staging import (
    Limits, Entry, Snapshot, StagingError, DIR, _absolute_dir, _read, _selection,
    _outside_source,
)

class ArtifactRetained(StagingError):
    def __init__(self,locator):
        super().__init__('staging failed; private partial artifact retained, locator is not ownership')
        self.retained_locator=str(locator)
        self.locator_is_ownership=False

def _limits(limits):
    if sys.platform not in ('linux','darwin'):raise StagingError('descriptor staging supports Linux/macOS only')
    if type(limits) is not Limits or any(type(v) is not int or v<=0 for v in vars(limits).values()):raise StagingError('invalid limits')

def _bundle(parent,payloads,metadata,source_identity):
    pfd=_absolute_dir(parent);dfd=None;name=None
    try:
        pst=os.fstat(pfd)
        if pst.st_uid!=os.getuid() or stat.S_IMODE(pst.st_mode)&0o077:raise StagingError('output parent must be private and owned')
        _outside_source(pfd,source_identity)
        proposed='project-review-'+uuid.uuid4().hex
        os.mkdir(proposed,0o700,dir_fd=pfd);name=proposed
        dfd=os.open(name,DIR,dir_fd=pfd)
        dst=os.fstat(dfd)
        for index,data in enumerate(payloads):
            fd=os.open('%04d.blob'%index,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=dfd)
            with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        fd=os.open('manifest.json',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=dfd)
        with os.fdopen(fd,'w',encoding='utf-8') as f:json.dump(metadata,f,sort_keys=True,allow_nan=False);f.flush();os.fsync(f.fileno())
        os.fsync(dfd);os.fsync(pfd)
        _outside_source(pfd,source_identity)
        current=_absolute_dir(parent)
        try:
            now=os.fstat(current)
            if (pst.st_dev,pst.st_ino)!=(now.st_dev,now.st_ino):raise StagingError('output parent moved')
            child=os.open(name,DIR,dir_fd=current)
            try:
                cst=os.fstat(child)
                if (dst.st_dev,dst.st_ino)!=(cst.st_dev,cst.st_ino):raise StagingError('output child replaced')
            finally:os.close(child)
        finally:os.close(current)
        return Path(parent)/name
    except BaseException as error:
        if name is not None:raise ArtifactRetained(Path(parent)/name) from error
        raise
    finally:
        if dfd is not None:os.close(dfd)
        os.close(pfd)

def stage_explicit(source_root,paths,private_parent,*,limits=Limits()):
    _limits(limits);paths=_selection(paths,limits);fd=_absolute_dir(source_root)
    try:
        root=os.fstat(fd);entries=[];blobs=[];total=0
        for path in paths:
            entry,data=_read(fd,path,limits);total+=len(data)
            if total>limits.total:raise StagingError('total limit')
            entries.append(entry);blobs.append(data)
        snapshot=Snapshot((root.st_dev,root.st_ino),tuple(entries))
        bundle=_bundle(private_parent,blobs,{'kind':'snapshot','entries':[vars(e) for e in entries]},snapshot.root_identity)
        return bundle,snapshot
    finally:os.close(fd)

def quarantine_proposal(source_root,manifest,outputs,private_parent,*,limits=Limits()):
    import hashlib,re
    _limits(limits)
    if type(manifest) is not Snapshot or type(manifest.entries) is not tuple:raise StagingError('trusted snapshot required')
    if any(type(e) is not Entry or type(e.size) is not int or not 0<=e.size<=limits.per_file or type(e.sha256) is not str or not re.fullmatch('[0-9a-f]{64}',e.sha256) for e in manifest.entries):raise StagingError('invalid entries')
    paths=_selection(tuple(e.path for e in manifest.entries),limits)
    if type(outputs) is not dict or not 0<len(outputs)<=limits.count:raise StagingError('bounded output mapping required')
    copied=dict(outputs)
    if any(type(p) is not str or p not in paths or type(data) is not bytes or len(data)>limits.per_file for p,data in copied.items()) or sum(map(len,copied.values()))>limits.total:raise StagingError('invalid output')
    fd=_absolute_dir(source_root)
    try:
        root=os.fstat(fd)
        if manifest.root_identity!=(root.st_dev,root.st_ino):raise StagingError('source root changed')
        total=0
        for expected in manifest.entries:
            actual,_=_read(fd,expected.path,limits);total+=actual.size
            if actual!=expected or total>limits.total:raise StagingError('source preimage conflict')
        selected=sorted(copied)
        return _bundle(private_parent,[copied[p] for p in selected],{'kind':'proposal-only-not-applied','entries':[
            {'path':p,'sha256':hashlib.sha256(copied[p]).hexdigest(),'size':len(copied[p]),'preimage':next(e.sha256 for e in manifest.entries if e.path==p)} for p in selected]},manifest.root_identity)
    finally:os.close(fd)
