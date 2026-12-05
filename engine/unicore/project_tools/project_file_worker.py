"""Selected-file tools. Container worker only; no shell, imports, or code execution API.

The transport must supply the OS isolation. This module alone is not a sandbox.
Logical project paths map to flat private files, never arbitrary filesystem paths.
"""
import base64
import hashlib
import json
import os
import re
import stat
import sys
import uuid

COUNT = 64
FILE_BYTES = 1024 * 1024
TOTAL_BYTES = 8 * 1024 * 1024
FRAME_BYTES = 12 * 1024 * 1024
CALL_BYTES = 128 * 1024
SHA = re.compile(r'[a-f0-9]{64}')
DENIED = {'.git', '.ssh', '.aws', '.azure', '.config', '.claude', '.codex',
          '.npmrc', '.netrc', 'credentials', 'credentials.json', 'id_rsa', 'id_ed25519'}

class ToolError(ValueError):
    pass

class MutationUncertain(ToolError):
    pass

def digest(data): return hashlib.sha256(data).hexdigest()

def pairs(items):
    out={}
    for key,value in items:
        if key in out or key in ('__proto__','constructor','prototype'): raise ToolError('invalid_json')
        out[key]=value
    return out

def reject_constant(_): raise ToolError('invalid_json')

def decode_json(raw):
    return json.loads(raw,object_pairs_hook=pairs,parse_constant=reject_constant)

def path_ok(path):
    if type(path) is not str or len(path)>1024 or not re.fullmatch(r'[A-Za-z0-9_. /-]+',path): raise ToolError('invalid_path')
    parts=path.split('/')
    if len(parts)>16 or any(p in ('','.','..') or p!=p.strip() for p in parts): raise ToolError('invalid_path')
    if any(p.lower() in DENIED or p.lower()=='.env' or p.lower().startswith('.env.') or p.lower().endswith(('.pem','.key','.p12','.pfx')) for p in parts): raise ToolError('denied_path')

def decode_blob(value):
    if type(value) is not str or len(value)>((FILE_BYTES+2)//3)*4: raise ToolError('file_limit')
    data=base64.b64decode(value,validate=True)
    if len(data)>FILE_BYTES: raise ToolError('file_limit')
    return data

def validate_call(tool,args):
    if type(args) is not dict: raise ToolError('invalid_arguments')
    fields={'read_text':{'path','offset','limit'},'write_text':{'path','expected_sha256','text'},
            'replace_text':{'path','expected_sha256','old','new'},'export':set()}
    if type(tool) is not str or tool not in fields or set(args)!=fields[tool]: raise ToolError('unknown_tool_or_fields')
    if tool=='export': return
    path_ok(args['path'])
    if tool=='read_text':
        if type(args['offset']) is not int or args['offset']<0 or type(args['limit']) is not int or not 1<=args['limit']<=32768: raise ToolError('read_bounds')
    else:
        if type(args['expected_sha256']) is not str or not SHA.fullmatch(args['expected_sha256']): raise ToolError('invalid_preimage')
        names=('text',) if tool=='write_text' else ('old','new')
        for name in names:
            if type(args[name]) is not str or len(args[name].encode('utf-8'))>16384: raise ToolError('edit_limit')
        if tool=='replace_text' and not args['old']: raise ToolError('empty_match')

class SelectedProjectStore:
    def __init__(self,root,files):
        self.fd=None;self.entries={};self.sizes={};self.poisoned=False
        if type(files) is not list or not 0<len(files)<=COUNT: raise ToolError('file_count')
        validated=[];names=set();total=0
        for item in files:
            if type(item) is not dict or set(item)!={'path','sha256','data'}: raise ToolError('init_schema')
            path_ok(item['path']);fold=item['path'].casefold()
            if fold in names: raise ToolError('duplicate_path')
            names.add(fold);data=decode_blob(item['data'])
            if type(item['sha256']) is not str or digest(data)!=item['sha256']: raise ToolError('init_hash')
            total+=len(data)
            if total>TOTAL_BYTES: raise ToolError('total_limit')
            validated.append((item['path'],data))
        os.mkdir(root,0o700)
        self.fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
        try:
            for index,(path,data) in enumerate(validated):
                name='%04d.blob'%index
                f=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=self.fd)
                with os.fdopen(f,'wb') as stream: stream.write(data);stream.flush();os.fsync(stream.fileno())
                self.entries[path]=name;self.sizes[path]=len(data)
            os.fsync(self.fd)
        except BaseException:
            self.close();raise
    def close(self):
        if self.fd is not None: os.close(self.fd);self.fd=None
    def _read(self,path):
        if path not in self.entries: raise ToolError('unselected_path')
        fd=os.open(self.entries[path],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=self.fd)
        with os.fdopen(fd,'rb') as stream:
            before=os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size>FILE_BYTES: raise ToolError('unsafe_workspace_file')
            data=stream.read(FILE_BYTES+1);after=os.fstat(stream.fileno())
        stamp=lambda s:(s.st_dev,s.st_ino,s.st_mode,s.st_nlink,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if len(data)>FILE_BYTES or len(data)!=before.st_size or stamp(before)!=stamp(after): raise ToolError('workspace_file_changed')
        return data
    def _write(self,path,data):
        if len(data)>FILE_BYTES or sum(self.sizes.values())-self.sizes[path]+len(data)>TOTAL_BYTES: raise ToolError('output_limit')
        name='.write-'+uuid.uuid4().hex
        renamed=False
        try:
            fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=self.fd)
            with os.fdopen(fd,'wb') as stream: stream.write(data);stream.flush();os.fsync(stream.fileno())
            # Once replace is attempted, an I/O failure is NOT proof of no edit.
            self.poisoned=True
            try:
                os.replace(name,self.entries[path],src_dir_fd=self.fd,dst_dir_fd=self.fd)
                renamed=True;self.sizes[path]=len(data)
                os.fsync(self.fd)
            except BaseException as error:
                raise MutationUncertain('mutation_uncertain') from error
            self.poisoned=False
        finally:
            if not renamed:
                try: os.unlink(name,dir_fd=self.fd)
                except FileNotFoundError: pass
    def call(self,tool,args):
        if self.poisoned: raise MutationUncertain('worker_poisoned')
        validate_call(tool,args)
        if tool=='export':
            result=[];total=0
            for path in self.entries:
                data=self._read(path);total+=len(data)
                if total>TOTAL_BYTES:raise ToolError('output_limit')
                result.append({'path':path,'sha256':digest(data),'data':base64.b64encode(data).decode('ascii')})
            return {'files':result}
        path=args['path'];before=self._read(path);sha=digest(before)
        if tool=='read_text':
            text=before.decode('utf-8');offset=args['offset'];end=min(len(text),offset+args['limit'])
            if offset>len(text): raise ToolError('read_bounds')
            return {'path':path,'sha256':sha,'size':len(before),'offset':offset,'next_offset':end,
                    'truncated':end<len(text),'text':text[offset:end]}
        if sha!=args['expected_sha256']: raise ToolError('stale_preimage')
        if tool=='write_text': data=args['text'].encode('utf-8')
        else:
            text=before.decode('utf-8')
            if text.count(args['old'])!=1: raise ToolError('match_count')
            data=text.replace(args['old'],args['new'],1).encode('utf-8')
        self._write(path,data)
        return {'path':path,'before_sha256':sha,'sha256':digest(data),'size':len(data),'workspace_only':True}

def frame(limit):
    raw=sys.stdin.buffer.readline(limit+1)
    if not raw or len(raw)>limit or not raw.endswith(b'\n'): raise ToolError('frame_limit')
    return decode_json(raw)

def emit(value):
    raw=json.dumps(value,ensure_ascii=True,allow_nan=False,separators=(',',':')).encode()+b'\n'
    if len(raw)>FRAME_BYTES:raise ToolError('response_limit')
    sys.stdout.buffer.write(raw);sys.stdout.buffer.flush()

def main():
    store=None
    try:
        initial=frame(FRAME_BYTES)
        if type(initial) is not dict or set(initial)!={'type','files'} or initial['type']!='init':raise ToolError('init_schema')
        store=SelectedProjectStore('/workspace/project',initial['files'])
        emit({'type':'ready','selected':len(store.entries),'shell_enabled':False})
        seen=set()
        for _ in range(4096):
            request=frame(CALL_BYTES)
            if type(request) is not dict or set(request)!={'id','tool','args'}:raise ToolError('request_schema')
            ident=request['id']
            if type(ident) is not str or not re.fullmatch('[a-z0-9-]{1,64}',ident) or ident in seen:raise ToolError('request_identity')
            seen.add(ident)
            try:result=store.call(request['tool'],request['args']);emit({'id':ident,'ok':True,'result':result})
            except MutationUncertain:
                emit({'id':ident,'ok':False,'error':'mutation_uncertain','worker_poisoned':True})
                return 2
            except (ValueError,OSError,UnicodeError,TypeError,RecursionError):
                if store.poisoned:
                    emit({'id':ident,'ok':False,'error':'mutation_uncertain','worker_poisoned':True})
                    return 2
                emit({'id':ident,'ok':False,'error':'tool_request_rejected'})
        return 2
    except (ValueError,OSError,UnicodeError,TypeError,RecursionError):
        return 2
    finally:
        if store:store.close()

if __name__=='__main__':sys.exit(main())
