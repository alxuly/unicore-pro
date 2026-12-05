"""Host-selected file session: private PermissionBroker, verified worker, review only.

Requires an independently verified credential-free container transport. Test
transports are not isolation evidence. No native/model endpoint or apply API.
"""
import base64
import difflib
import hashlib
import json
import re
import socket
import threading
import time
import uuid
from pathlib import Path

from . import project_file_worker as worker
from . import portable_project_staging as staging
from unicore.native_approval.host_session import NativeApprovalHost

class SessionError(ValueError): pass

class ProjectToolsSession:
    def __init__(self,source_root,paths,private_parent,transport,*,approval_timeout=10):
        if type(approval_timeout) is not int or not 1<=approval_timeout<=30:raise SessionError('invalid approval deadline')
        self.source_root=source_root;self.parent=private_parent;self.transport=transport
        self.timeout=approval_timeout;self.cancel=threading.Event();self.poisoned=False
        self.serial=threading.Lock();self.snapshot_path,self.snapshot=staging.stage_explicit(source_root,paths,private_parent)
        self.data={};fd=staging._absolute_dir(self.snapshot_path)
        try:
            for i,entry in enumerate(self.snapshot.entries):
                actual,data=staging._read(fd,'%04d.blob'%i,staging.Limits())
                if actual.sha256!=entry.sha256 or actual.size!=entry.size:raise SessionError('snapshot changed')
                self.data[entry.path]=data
        finally:staging.os.close(fd)
        parent,self.peer=socket.socketpair();self.host=NativeApprovalHost('project-tools-'+str(uuid.uuid4()),parent,self.cancel)
        self.peer.settimeout(.1)
        try:
            files=[{'path':p,'sha256':worker.digest(data),'data':base64.b64encode(data).decode()} for p,data in self.data.items()]
            ready=transport.start(files,cancel=self.cancel)
            if type(ready) is not dict or set(ready)!={'type','selected','shell_enabled'} or ready['type']!='ready' or type(ready['selected']) is not int or ready['selected']!=len(files) or ready['shell_enabled'] is not False:raise SessionError('invalid worker ready')
            self.original=dict(self.data)
        except BaseException:
            self.close();raise
    def next_event(self,timeout=.1):return self.host.next_event(timeout)
    def approve(self,request_id,allow):return self.host.approve(request_id,allow)
    def _ensure(self):
        if self.cancel.is_set() or self.poisoned:raise SessionError('session stopped or uncertain; do not replay')
    def _approval(self,tool,args,before,after):
        mapping={'read_text':'Read','write_text':'Write','replace_text':'Edit'}
        body={'operation':tool,'args':args,'before_sha256':worker.digest(before),'after_sha256':worker.digest(after),
              'scope':'selected-project-workspace-only'}
        raw=json.dumps(body,sort_keys=True,ensure_ascii=True,allow_nan=False,separators=(',',':'))
        if len(raw.encode())>32768:raise SessionError('approval input limit')
        rid=str(uuid.uuid4());tid='project-'+str(uuid.uuid4());toolname=mapping[tool]
        digest=hashlib.sha256((toolname+'\0'+tid+'\0'+raw).encode()).hexdigest()
        frame={'type':'approval_request','request_id':rid,'tool_name':toolname,'tool_use_id':tid,
               'input_json':raw,'digest':digest,'timeout_ms':self.timeout*1000}
        deadline=time.monotonic()+self.timeout
        self.peer.sendall(json.dumps(frame,ensure_ascii=True).encode()+b'\n');buf=b''
        while b'\n' not in buf:
            self._ensure()
            if time.monotonic()>=deadline:raise SessionError('approval expired')
            try:chunk=self.peer.recv(4096)
            except socket.timeout:continue
            if not chunk:raise SessionError('approval channel closed')
            buf+=chunk
            if len(buf)>8192:raise SessionError('approval response limit')
        line,extra=buf.split(b'\n',1)
        decision=worker.decode_json(line)
        expected={'type':'approval_decision','request_id':rid,'digest':digest,'allow':True}
        if extra or decision!=expected or type(decision.get('allow')) is not bool or time.monotonic()>=deadline:raise SessionError('not explicitly approved')
        self._ensure()
    def call(self,tool,args,*,dispatch_guard=None):
        if tool not in ('read_text','write_text','replace_text'):raise SessionError('file tools only')
        if not self.serial.acquire(blocking=False):raise SessionError('concurrent request refused')
        try:
            self._ensure()
            args=worker.decode_json(json.dumps(args,ensure_ascii=True,allow_nan=False))
            worker.validate_call(tool,args);path=args['path']
            if path not in self.data:raise SessionError('unselected path')
            before=self.data[path];after=before
            if tool=='read_text' and args['offset']>len(before.decode('utf-8')):raise SessionError('read bounds')
            if tool!='read_text':
                if args['expected_sha256']!=worker.digest(before):raise SessionError('stale host preimage')
                if tool=='write_text':after=args['text'].encode()
                else:
                    text=before.decode('utf-8')
                    if text.count(args['old'])!=1:raise SessionError('match count')
                    after=text.replace(args['old'],args['new'],1).encode()
                if len(after)>worker.FILE_BYTES or sum(map(len,self.data.values()))-len(before)+len(after)>worker.TOTAL_BYTES:raise SessionError('output limit')
            self._approval(tool,args,before,after)
            if dispatch_guard is not None:
                dispatch_guard()
                self._ensure()
            try:result=self.transport.call(tool,args,cancel=self.cancel)
            except BaseException:
                self.poisoned=True;raise
            self._ensure()
            if tool=='read_text':
                text=before.decode('utf-8');offset=args['offset'];end=min(len(text),offset+args['limit'])
                expected={'path':path,'sha256':worker.digest(before),'size':len(before),'offset':offset,'next_offset':end,
                          'truncated':end<len(text),'text':text[offset:end]}
            else:expected={'path':path,'before_sha256':worker.digest(before),'sha256':worker.digest(after),'size':len(after),'workspace_only':True}
            if result!=expected or any(type(result.get(k)) is not type(v) for k,v in expected.items()):
                self.poisoned=True;raise SessionError('worker result mismatch; no replay')
            self.data[path]=after
            return result
        finally:self.serial.release()
    def review(self):
        if not self.serial.acquire(blocking=False):raise SessionError('concurrent request refused')
        try:
            self._ensure()
            try:export=self.transport.call('export',{},cancel=self.cancel)
            except BaseException:self.poisoned=True;raise
            self._ensure()
            try:
                if type(export) is not dict or set(export)!={'files'} or type(export['files']) is not list or len(export['files'])!=len(self.data):
                    self.poisoned=True;raise SessionError('invalid export')
                found={}
                for entry in export['files']:
                    if type(entry) is not dict or set(entry)!={'path','sha256','data'} or type(entry['path']) is not str or entry['path'] not in self.data or entry['path'] in found:
                        self.poisoned=True;raise SessionError('invalid export entry')
                    data=worker.decode_blob(entry['data']);path=entry['path']
                    if data!=self.data[path] or entry['sha256']!=worker.digest(data):
                        self.poisoned=True;raise SessionError('unapproved worker change')
                    found[path]=data
            except Exception as error:
                self.poisoned=True
                raise SessionError('invalid worker export; no replay') from error
            original={e.path:e for e in self.snapshot.entries}
            changed={p:data for p,data in found.items() if worker.digest(data)!=original[p].sha256}
            if not changed:
                self._ensure()
                return {'status':'no-changes','applied':False}
            self._ensure()
            proposal=staging.quarantine_proposal(self.source_root,self.snapshot,changed,self.parent)
            # Retain bounded artifacts on late cancellation, never path-based delete.
            if self.cancel.is_set():raise SessionError('cancelled after quarantine; retained artifact is not apply authority')
            rendered=self._render_review(changed)
            self._ensure()
            return {'status':'review-ready','applied':False,'quarantine_path':str(proposal),
                    'review':rendered,
                    'changes':[{'path':p,'before_sha256':original[p].sha256,'after_sha256':worker.digest(data),'size':len(data)} for p,data in changed.items()]}
        finally:self.serial.release()
    def _render_review(self,changed):
        def lines(data):
            return [json.dumps(line[:256],ensure_ascii=True)+'\n' for line in data[:32768].decode('utf-8','backslashreplace').splitlines()[:64]]
        chunks=['SELECTED PROJECT FILE TOOLS. REVIEW ONLY, NOT APPLIED. Preview bounded.\n']
        for path in sorted(changed):
            chunks.extend(difflib.unified_diff(lines(self.original[path]),lines(changed[path]),fromfile='before/'+path,tofile='proposed/'+path,n=2))
        text=''.join(chunks)
        return text[:8192]+('\n[preview truncated]' if len(text)>8192 else '')
    def close(self):
        self.cancel.set();issues=[]
        try:
            if not self.host.close():issues.append('approval cleanup')
        except Exception:issues.append('approval cleanup')
        try:self.peer.close()
        except Exception:issues.append('approval channel')
        try:
            result=self.transport.close()
            if result is not True:issues.append('worker cleanup uncertain')
        except Exception:issues.append('worker cleanup uncertain')
        return {'cleanup_confirmed':not issues,'issues':issues}
