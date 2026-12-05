"""OFFLINE FIXTURE ONLY: deterministic fixed subprocess replace-once, never apply.

No model, shell, network or auth. Subprocess is NOT a security sandbox. All arguments and manifests
are host-owned, explicitly authorized selection, not worker-authored permissions.
Cancellation is checked at synchronous boundaries, not transactional with return.
"""
from dataclasses import dataclass
from pathlib import Path
import base64
import os
import selectors
import subprocess
import sys
import time
import difflib
import hashlib
import json
import threading
from . import native_project_staging as staging

LIMITS = staging.Limits(count=16, per_file=65536, total=262144, depth=12)

class Cancelled(RuntimeError): pass

class ProposalRetained(RuntimeError):
    """Aborted run; path is an untrusted historical locator, not a cleanup handle."""
    def __init__(self, path, *, cancelled=False):
        self.retained_path = str(path)
        self.cancelled = cancelled
        super().__init__('run aborted; proposal may be retained; no result published')

@dataclass(frozen=True)
class Replacement:
    path: str
    old: bytes
    new: bytes

@dataclass(frozen=True)
class PreparedJob:
    source_root: str
    private_parent: str
    snapshot_path: str
    snapshot: staging.Snapshot
    replacements: tuple
    digest: str

@dataclass(frozen=True)
class ReviewResult:
    label: str
    job_digest: str
    quarantine_path: str
    review: str
    applied: bool = False

def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled('fixture cancelled; no result published')

def _digest(job):
    payload = {'source':job.source_root,'parent':job.private_parent,'bundle':job.snapshot_path,
               'root':job.snapshot.root_identity,'entries':[vars(e) for e in job.snapshot.entries],
               'replacements':[{'path':r.path,'old':r.old.hex(),'new':r.new.hex()} for r in job.replacements]}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def prepare_job(source_root, paths, private_parent, replacements):
    """Stage explicitly selected files and bind exact byte replacements to digest."""
    paths = staging._selection(paths, LIMITS)
    if type(replacements) is not dict or not 0 < len(replacements) <= LIMITS.count:
        raise staging.StagingError('explicit bounded replacements required')
    rules = []
    for path, pair in replacements.items():
        if path not in paths or type(pair) is not tuple or len(pair) != 2:
            raise staging.StagingError('replacement outside selection or malformed')
        old, new = pair
        if type(old) is not bytes or type(new) is not bytes or not old or max(len(old),len(new)) > LIMITS.per_file:
            raise staging.StagingError('bounded exact nonempty old bytes required')
        rules.append(Replacement(path,old,new))
    if sum(len(r.old)+len(r.new) for r in rules) > LIMITS.total:
        raise staging.StagingError('replacement total limit')
    bundle, snapshot = staging.stage_explicit(source_root,paths,private_parent,limits=LIMITS)
    partial = PreparedJob(str(source_root),str(private_parent),str(bundle),snapshot,tuple(sorted(rules,key=lambda r:r.path)),'')
    return PreparedJob(partial.source_root,partial.private_parent,partial.snapshot_path,partial.snapshot,partial.replacements,_digest(partial))

def _snapshot_bytes(job):
    fd = staging._absolute_dir(job.snapshot_path)
    try:
        result = {}
        for index, expected in enumerate(job.snapshot.entries):
            actual, data = staging._read(fd,'%04d.blob'%index,LIMITS)
            if actual.sha256 != expected.sha256 or actual.size != expected.size:
                raise staging.StagingError('snapshot blob changed')
            result[expected.path] = data
        return result
    finally:
        staging.os.close(fd)

def _fixed_worker(job, before, cancel=None):
    """Fixed subprocess, bounded pipes/deadline. NOT untrusted-code isolation."""
    enc = lambda b: base64.b64encode(b).decode('ascii')
    payload = json.dumps([{'data':enc(before[r.path]),'old':enc(r.old),'new':enc(r.new)}
                          for r in job.replacements],separators=(',',':')).encode()
    if len(payload)>1048576:
        raise staging.StagingError('worker input limit')
    _check_cancel(cancel)
    proc = subprocess.Popen([sys.executable,'-I',str(Path(__file__).with_name('native_fixture_worker.py').absolute())],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,cwd='/',
        env={'PATH':os.defpath,'LANG':'C.UTF-8'},close_fds=True)
    selector = selectors.DefaultSelector()
    stdout,stderr = bytearray(),bytearray()
    sent = 0
    deadline = time.monotonic()+5
    try:
        for pipe,event in ((proc.stdin,selectors.EVENT_WRITE),(proc.stdout,selectors.EVENT_READ),(proc.stderr,selectors.EVENT_READ)):
            os.set_blocking(pipe.fileno(),False)
            selector.register(pipe,event)
        while selector.get_map():
            _check_cancel(cancel)
            if time.monotonic()>deadline:
                raise staging.StagingError('worker deadline')
            for key,_ in selector.select(0.025):
                pipe=key.fileobj
                if pipe is proc.stdin:
                    try: sent+=os.write(pipe.fileno(),payload[sent:sent+65536])
                    except BrokenPipeError: sent=len(payload)
                    if sent==len(payload):
                        selector.unregister(pipe); pipe.close()
                else:
                    data=os.read(pipe.fileno(),65536)
                    if not data:
                        selector.unregister(pipe); pipe.close(); continue
                    target=stdout if pipe is proc.stdout else stderr
                    target.extend(data)
                    if len(stdout)>524288 or len(stderr)>4096:
                        raise staging.StagingError('worker output limit')
        rc=proc.wait(timeout=max(0.01,deadline-time.monotonic()))
        _check_cancel(cancel)
        if rc!=0 or stderr:
            raise staging.StagingError('fixed worker failed')
        values=json.loads(stdout)
        if type(values) is not list or len(values)!=len(job.replacements):
            raise staging.StagingError('worker output schema')
        output={}
        for rule,value in zip(job.replacements,values):
            if type(value) is not str:
                raise staging.StagingError('worker output type')
            output[rule.path]=base64.b64decode(value,validate=True)
        return output
    finally:
        selector.close()
        try:
            if proc.poll() is None:
                try: proc.terminate()
                except ProcessLookupError: pass
                try: proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    try: proc.kill()
                    except ProcessLookupError: pass
                    proc.wait(timeout=1)
        finally:
            for pipe in (proc.stdin,proc.stdout,proc.stderr):
                if not pipe.closed: pipe.close()


def _review(before, outputs):
    # Escape controls/ANSI/bidi; cap each side before diff to bound computation.
    def lines(data):
        return [json.dumps(line[:256],ensure_ascii=True)+'\n' for line in data[:32768].decode('utf-8','backslashreplace').splitlines()[:64]]
    chunks = ['OFFLINE FIXTURE ONLY. Truncated previews; quarantine only, NOT APPLIED.\n']
    for path in sorted(outputs):
        chunks.extend(difflib.unified_diff(lines(before[path]),lines(outputs[path]),fromfile='before/'+path,tofile='proposed/'+path,n=2))
    text = ''.join(chunks)
    return text[:8192] + ('\n[preview truncated]' if len(text)>8192 else '')

def run_fixed_job(job, *, cancel=None):
    """Verify snapshot, run fixed fixture, validate/quarantine, return safe preview.

The returned path is a proposal, never authorization to apply. Source changes
invalidate quarantine preimages. Cancels after return cannot retract a result.
"""
    if type(job) is not PreparedJob or _digest(job) != job.digest:
        raise staging.StagingError('job digest mismatch')
    if cancel is not None and not isinstance(cancel,threading.Event):
        raise staging.StagingError('invalid cancellation event')
    _check_cancel(cancel)
    before = _snapshot_bytes(job)
    _check_cancel(cancel)
    output = _fixed_worker(job,before,cancel)
    _check_cancel(cancel)
    if type(output) is not dict or set(output) != {r.path for r in job.replacements}:
        raise staging.StagingError('unexpected worker outputs')
    # Quarantine enforces path, size, type and all-source-preimage checks.
    quarantine = None
    try:
        quarantine = staging.quarantine_proposal(job.source_root,job.snapshot,output,job.private_parent,limits=LIMITS)
        _check_cancel(cancel)
        review = _review(before,output)
        _check_cancel(cancel)
        return ReviewResult('offline-fixed-fixture',job.digest,str(quarantine),review)
    except BaseException as error:
        if quarantine is not None:
            # Path-only staging API cannot prove ownership after a rename race.
            # Never delete/reopen this locator; retain evidence, publish no result.
            raise ProposalRetained(quarantine, cancelled=isinstance(error, (Cancelled, KeyboardInterrupt))) from error
        raise
