""
from . import platform_compat
from dataclasses import dataclass,asdict,replace
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid
from urllib.parse import urlsplit
from urllib.request import Request,build_opener,ProxyHandler,HTTPRedirectHandler
from .config import ModelProfile
from .managed_workspace import open_managed_layout,ManagedLayout

WORKING_KEY='HOST_ALPHA_OFFICE_KEY'
EXPERT_KEY='HOST_ALPHA_EXPERT_KEY'
GENERATION_ENV='UNICORE_OFFICE_GENERATION'
GENERATION_HEADER='X-Unicore-Office-Generation'
MAX_BYTES=128*1024
BOOTSTRAP='import sys,importlib.util; p=sys.argv[1]; s=importlib.util.spec_from_file_location("host",p+"/__init__.py",submodule_search_locations=[p]); m=importlib.util.module_from_spec(s); sys.modules["host"]=m; s.loader.exec_module(m); from host.office.mcp_server import main; sys.argv=["host-office-mcp"]; sys.exit(main())'

class ManagedOfficeError(ValueError):pass

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def _json(data):
    return json.dumps(data,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode()

def _read(layout,path):
    path=layout.contains(path)
    fd=os.open(path,os.O_RDONLY|platform_compat.O_NONBLOCK|platform_compat.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=platform_compat.getuid() or stat.S_IMODE(info.st_mode)!=0o600 or info.st_size>MAX_BYTES:
            raise ManagedOfficeError('Managed Office file is not private bounded regular data')
        data=stream.read(MAX_BYTES+1)
        after=os.fstat(stream.fileno())
        if len(data)>MAX_BYTES or (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
            raise ManagedOfficeError('Managed Office file changed')
    try:return data,json.loads(data)
    except (ValueError,UnicodeError,RecursionError):raise ManagedOfficeError('Managed Office data is invalid') from None

def _endpoint(value):
    parsed=urlsplit(value)
    if parsed.scheme!='http' or parsed.hostname!='127.0.0.1' or parsed.port is None or parsed.path!='/v1' or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ManagedOfficeError('Managed Office requires the explicit local HOST router')
    return value

def router_identity(base_url,key):
    _endpoint(base_url)
    if not isinstance(key,str) or not key or len(key)>8192 or any(ord(c)<33 or ord(c)>126 for c in key):
        raise ManagedOfficeError('Managed Office router credential is unavailable')
    request=Request(base_url+'/office/identity',headers={'Authorization':'Bearer '+key},method='GET')
    try:
        with build_opener(ProxyHandler({}),_NoRedirect()).open(request,timeout=5) as response:
            if response.status!=200:raise ValueError('status')
            raw=response.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:raise ValueError('size')
        value=json.loads(raw)
        if set(value)!={'schema_version','owner_id','generation','evidence','routes'} or value['schema_version']!=1 or value['evidence']!='authenticated_router_configuration_not_model_health':raise ValueError('schema')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',value['owner_id']) or not re.fullmatch(r'[0-9a-f]{64}',value['generation']):raise ValueError('identity')
        rows=value['routes']
        if not isinstance(rows,list) or not 1<=len(rows)<=64:raise ValueError('routes')
        seen=set()
        for row in rows:
            if set(row)!={'route','role','configured_state'} or not re.fullmatch(r'[A-Za-z0-9_:-]{1,128}',row['route']) or row['route'] in seen or row['role'] not in ('main','helper','expert') or row['configured_state'] not in ('ready','starting','stopped','error','off'):raise ValueError('route')
            seen.add(row['route'])
        return value
    except Exception as exc:
        if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
        raise ManagedOfficeError('Managed Office router identity is unavailable; no model request was sent') from None

def _host(layout):
    from .handoff import discover_host
    host=discover_host(layout.project)
    if host is None:raise ManagedOfficeError('Reviewed HOST runtime is unavailable')
    return host

def _command(host):return [host.python,'-I','-B','-c',BOOTSTRAP,str(host.package)]

def _paths(directory):return {name:str(directory/'bridge'/name) for name in ('config','state','data')}

def _mcp(layout,directory,host,profile,generation):
    return {'command':_command(host),'env':{'HOST_OFFICE_URL':profile.base_url,'HOST_OFFICE_ROOT':str(layout.project),'HOST_OFFICE_PATHS':json.dumps(_paths(directory),sort_keys=True),'HOST_OFFICE_EXECUTOR':'alpha',GENERATION_ENV:generation,'UNICORE_OFFICE_SNAPSHOT_SHA256':hashlib.sha256(_read(layout,directory/'bridge/state/office-routes.json')[0]).hexdigest()},'env_refs':{'HOST_OFFICE_EXPERT_KEY':EXPERT_KEY},'timeout':120}

@dataclass(frozen=True)
class ManagedOfficeContract:
    layout:object
    office_path:Path
    profile_path:Path
    profile:ModelProfile
    nonce:str
    owner_id:str
    generation:str
    host_digest:str
    evidence_rows:tuple
    file_hashes:tuple
    helpers:tuple
    session_id:str|None=None
    @property
    def directory(self):return self.office_path.parent
    @property
    def binding(self):
        return {'office_id':self.owner_id,'project':str(self.layout.project),'executor':'alpha','managed':{'schema_version':1,'namespace_id':self.layout.namespace_id,'registry_sha256':self.layout.registry_sha256,'launch_id':self.nonce,'generation':self.generation}}
    def read_pinned(self,path):
        self.layout.validate()
        path=self.layout.contains(path)
        expected=dict(self.file_hashes).get(str(path))
        if expected is None:raise ManagedOfficeError('Managed Office file is outside the pinned contract')
        raw,value=_read(self.layout,path)
        if hashlib.sha256(raw).hexdigest()!=expected:raise ManagedOfficeError('Managed Office configuration changed; no fallback')
        return value
    def validate(self, *, _credentials=None, _cancel_event=None):
        def check_cancel():
            if _cancel_event is not None and _cancel_event.is_set():raise ManagedOfficeError('Managed Office validation cancelled')
        check_cancel()
        if _credentials is not None and (type(_credentials) is not tuple or len(_credentials)!=2):raise ManagedOfficeError('Invalid private credential snapshot')
        self.layout.validate()
        if _host(self.layout).digest!=self.host_digest:raise ManagedOfficeError('Managed Office runtime changed')
        for path,digest in self.file_hashes:
            if hashlib.sha256(_read(self.layout,Path(path))[0]).hexdigest()!=digest:raise ManagedOfficeError('Managed Office configuration changed; no fallback')
        check_cancel()
        evidence=router_identity(self.profile.base_url,os.environ.get(WORKING_KEY) if _credentials is None else _credentials[0])
        check_cancel()
        if router_identity(self.profile.base_url,os.environ.get(EXPERT_KEY) if _credentials is None else _credentials[1])!=evidence:raise ManagedOfficeError('Managed Office expert router identity differs')
        check_cancel()
        rows=tuple((row['route'],row['role'],row['configured_state']) for row in evidence['routes'])
        if (evidence['owner_id'],evidence['generation'],rows)!=(self.owner_id,self.generation,self.evidence_rows):raise ManagedOfficeError('Managed Office owner or routes changed; no fallback')
        if self.session_id is not None:
            _,claim=_read(self.layout,self.directory/'claim.json')
            if claim!={'session_id':self.session_id,'binding':self.binding}:raise ManagedOfficeError('Managed Office launch claim changed')
        # Readiness performs I/O; recheck the local proof after it, immediately
        # before callers launch a bridge/provider or authorize a tool action.
        self.layout.validate()
        if _host(self.layout).digest!=self.host_digest:raise ManagedOfficeError('Managed Office runtime changed')
        for path,digest in self.file_hashes:
            if hashlib.sha256(_read(self.layout,Path(path))[0]).hexdigest()!=digest:raise ManagedOfficeError('Managed Office configuration changed; no fallback')
        return self
    def provider_factory(self,profile,cancel_event=None,semaphore=None):
        permitted=(self.profile,*(ModelProfile(**json.loads(raw)) for _,raw in self.helpers))
        if self.session_id is None or profile not in permitted:raise ManagedOfficeError('Managed Office provider is outside the claimed route allowlist')
        from .guarded_preflight import make_managed_provider
        return make_managed_provider(self,profile,cancel_event,semaphore)

def validate_managed_office(layout,office_config_path,main_profile_path,*,working_key=None,expert_key=None):
    return _load_managed_office(layout,office_config_path,main_profile_path,working_key=working_key,expert_key=expert_key)

def _load_managed_office(layout,office_config_path,main_profile_path,*,working_key=None,expert_key=None,resume_session=None):
    layout.validate()
    office_path=layout.contains(office_config_path);profile_path=layout.contains(main_profile_path)
    raw,value=_read(layout,office_path);main_raw,main=_read(layout,profile_path)
    if not isinstance(value,dict) or set(value)!={'office_id','project','helpers','mcp','managed'}:raise ManagedOfficeError('Fresh managed Office envelope is required')
    envelope=value['managed']
    expected_keys={'schema_version','namespace_id','registry_sha256','launch_id','owner_id','generation','main_sha256','host_sha256','routes','selected_routes'}
    if not isinstance(envelope,dict) or set(envelope)!=expected_keys:raise ManagedOfficeError('Managed Office envelope is invalid')
    nonce=envelope['launch_id']
    if not isinstance(nonce,str) or not re.fullmatch(r'[0-9a-f]{32}',nonce):raise ManagedOfficeError('Managed Office launch identity is invalid')
    directory=layout.state/'fresh-office'/nonce
    if office_path!=directory/'office.json' or profile_path!=directory/'main.json':raise ManagedOfficeError('Managed Office paths differ from their fresh scope')
    if resume_session is None and ((directory/'claim.json').exists() or (directory/'claim.json').is_symlink()):raise ManagedOfficeError('Managed Office launch is already consumed; prepare a new launch')
    host=_host(layout)
    if (envelope['schema_version'],envelope['namespace_id'],envelope['registry_sha256'],envelope['main_sha256'],envelope['host_sha256'])!=(1,layout.namespace_id,layout.registry_sha256,hashlib.sha256(main_raw).hexdigest(),host.digest):raise ManagedOfficeError('Managed Office namespace/profile/runtime binding differs')
    if value['project']!=str(layout.project) or value['office_id']!=envelope['owner_id']:raise ManagedOfficeError('Managed Office project or owner differs')
    try:profile=ModelProfile(**main)
    except (ValueError,TypeError):raise ManagedOfficeError('Managed Office main profile is invalid') from None
    _endpoint(profile.base_url)
    if profile.api_key_env!=WORKING_KEY:raise ManagedOfficeError('Managed Office credential reference differs')
    rows=envelope['routes']
    if not isinstance(rows,list) or not 1<=len(rows)<=64:raise ManagedOfficeError('Managed Office routes are invalid')
    # Authenticated evidence validates the full canonical row schema below.
    current=router_identity(profile.base_url,working_key if working_key is not None else os.environ.get(WORKING_KEY))
    if router_identity(profile.base_url,expert_key if expert_key is not None else os.environ.get(EXPERT_KEY))!=current:raise ManagedOfficeError('Managed Office expert router identity differs')
    if (envelope['owner_id'],envelope['generation'],rows)!=(current['owner_id'],current['generation'],current['routes']):raise ManagedOfficeError('Managed Office owner or routes changed; no fallback')
    ready={r['route']:r['role'] for r in rows if r['configured_state']=='ready'}
    selected=envelope['selected_routes']
    if not isinstance(selected,list) or not 1<=len(selected)<=17 or any(not isinstance(route,str) or route not in ready for route in selected) or len(set(selected))!=len(selected):raise ManagedOfficeError('Managed Office selected roles are invalid')
    if profile.model not in selected:raise ManagedOfficeError('Managed Office main is not selected')
    if ready.get(profile.model)!='main':raise ManagedOfficeError('Managed Office main is not configured ready')
    helpers=value['helpers']
    if not isinstance(helpers,dict) or len(helpers)>16:raise ManagedOfficeError('Managed Office helper allowlist is invalid')
    for route,data in helpers.items():
        try:helper=ModelProfile(**data)
        except (ValueError,TypeError):raise ManagedOfficeError('Managed Office helper profile is invalid') from None
        if route not in selected or ready.get(route)!='helper' or helper.model!=route or helper.base_url!=profile.base_url or helper.api_key_env!=WORKING_KEY:raise ManagedOfficeError('Managed Office helper binding differs')
    if value['mcp']!=_mcp(layout,directory,host,profile,envelope['generation']):raise ManagedOfficeError('Managed Office MCP command/environment differs')
    snapshot=directory/'bridge/state/office-routes.json'
    snapshot_raw,snapshot_value=_read(layout,snapshot)
    expected={r['route']:{'role':r['role'],'state':r['configured_state'],'name':r['route'],'about':''} for r in rows if r['route'] in selected}
    if snapshot_value!=expected:raise ManagedOfficeError('Managed Office role snapshot differs')
    files=((str(office_path),hashlib.sha256(raw).hexdigest()),(str(profile_path),hashlib.sha256(main_raw).hexdigest()),(str(snapshot),hashlib.sha256(snapshot_raw).hexdigest()))
    contract=ManagedOfficeContract(layout,office_path,profile_path,profile,nonce,envelope['owner_id'],envelope['generation'],host.digest,tuple((r['route'],r['role'],r['configured_state']) for r in rows),files,tuple((route,json.dumps(data,sort_keys=True)) for route,data in sorted(helpers.items())))
    if resume_session is not None:
        contract=replace(contract,session_id=resume_session)
        contract.validate()
    return contract

def _write(path,data):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|platform_compat.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb') as stream:stream.write(_json(data));stream.flush();os.fsync(stream.fileno())

def create_managed_office_files(layout,identity,main,helpers,*,working_key,expert_key,selected_routes):
    ""
    layout.validate();host=_host(layout);profile=ModelProfile(**main)
    observed=router_identity(profile.base_url,working_key)
    if observed!=identity:raise ManagedOfficeError('Managed Office routes changed before preparation')
    if router_identity(profile.base_url,expert_key)!=identity:raise ManagedOfficeError('Managed Office expert router identity differs')
    selected=list(selected_routes)
    ready={row['route']:row['role'] for row in identity['routes'] if row['configured_state']=='ready'}
    if not 1<=len(selected)<=17 or any(not isinstance(route,str) or route not in ready for route in selected) or len(set(selected))!=len(selected) or profile.model not in selected or any(route not in selected for route in helpers):raise ManagedOfficeError('Managed Office selected roles are invalid')
    layout.validate()
    root=layout.state/'fresh-office';root.mkdir(mode=0o700,exist_ok=True);layout.contains(root)
    nonce=uuid.uuid4().hex;directory=root/nonce;directory.mkdir(mode=0o700)
    for child in ('bridge','bridge/config','bridge/state','bridge/data'):
        layout.validate();(directory/child).mkdir(mode=0o700)
    _write(directory/'main.json',main)
    main_raw,_=_read(layout,directory/'main.json')
    rows=identity['routes']
    _write(directory/'bridge/state/office-routes.json',{r['route']:{'role':r['role'],'state':r['configured_state'],'name':r['route'],'about':''} for r in rows if r['route'] in selected})
    envelope={'schema_version':1,'namespace_id':layout.namespace_id,'registry_sha256':layout.registry_sha256,'launch_id':nonce,'owner_id':identity['owner_id'],'generation':identity['generation'],'main_sha256':hashlib.sha256(main_raw).hexdigest(),'host_sha256':host.digest,'routes':rows,'selected_routes':selected}
    _write(directory/'office.json',{'office_id':identity['owner_id'],'project':str(layout.project),'helpers':helpers,'mcp':_mcp(layout,directory,host,profile,identity['generation']),'managed':envelope})
    return validate_managed_office(layout,directory/'office.json',directory/'main.json',working_key=working_key,expert_key=expert_key)

def claim_managed_office(store,session_id,contract):
    contract.validate()
    session=store.load(session_id)
    if not store.private_files or Path(store.path).resolve()!=contract.layout.state/'sessions.sqlite3' or session['root']!=str(contract.layout.project) or session.get('parent_id') is not None or session['messages'] or session['profile']!=asdict(contract.profile):raise ManagedOfficeError('Managed Office requires a fresh private session with its exact profile')
    if session['agent']!='[unicore] Office '+contract.nonce or session['status']!='pending':raise ManagedOfficeError('Managed Office session is not newly bound to this launch')
    events=store.events(session_id)
    if len(events)!=1 or events[0]['kind']!='managed.scope':raise ManagedOfficeError('Managed Office session already has activity')
    from .managed_workspace import bind_managed_session
    bind_managed_session(store,session_id,contract.layout,resumed=True)
    claimed=replace(contract,session_id=session_id)
    _write(contract.directory/'claim.json',{'session_id':session_id,'binding':claimed.binding})
    store.event(session_id,'managed.office_claim',claimed.binding)
    store.event(session_id,'managed.office_runtime',{'schema_version':1,'runtime':_resume_runtime()})
    return claimed.validate()


# Resume is a separate authority path. Existing fresh claim is never rewritten.
from contextlib import contextmanager, ExitStack

def _resume_runtime():
    from .attempts import runtime_digest
    core=runtime_digest()
    if not core or hashlib.sha256(Path(__file__).read_bytes()).hexdigest()!=_OFFICE_CODE_DIGEST:raise ManagedOfficeError('Office resume runtime changed')
    return hashlib.sha256(_json({'core':core,'office':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})).hexdigest()

def _decoded(item):
    try:
        events=[dict(row,payload=json.loads(row['payload'])) for row in item['events']]
        messages=[dict(row,body=json.loads(row['body'])) for row in item['messages']]
        if any(not isinstance(m['body'],dict) for m in messages):raise ValueError()
        if any(not isinstance(e['payload'],dict) and e['kind']!='verification.spec_binding' for e in events):raise ValueError()
        return sorted(events,key=lambda e:e['seq']),sorted(messages,key=lambda e:e['seq'])
    except (ValueError,TypeError,RecursionError):raise ManagedOfficeError('Office resume history is invalid') from None

def _one(events,kind):
    values=[e['payload'] for e in events if e['kind']==kind]
    if len(values)!=1:raise ManagedOfficeError('Office resume proof is missing or ambiguous: '+kind)
    return values[0]

def _history_safe(item, *, initial=False):
    row=item['session'];events,messages=_decoded(item)
    if row['status']=='pending' and initial and not messages and not item['actions'] and not item['attempts']:return
    if row['status']!='completed' or not messages or messages[-1]['body'].get('role')!='assistant' or messages[-1]['body'].get('tool_calls'):
        raise ManagedOfficeError('Office resume requires completed idle history; no replay')
    if not item['attempts'] or any(a['state']!='closed' for a in item['attempts']):raise ManagedOfficeError('Office resume has an unfinished attempt')
    from .attempts import digest
    root=Path(row['root'])
    if root.resolve()!=root or not root.is_dir():raise ManagedOfficeError('Office resume root identity changed')
    info=root.stat()
    binding=digest({'root':str(root),'root_identity':[info.st_dev,info.st_ino],'profile':json.loads(row['profile'])})
    if any(a['binding']!=binding for a in item['attempts']+item['actions']):raise ManagedOfficeError('Office resume durable root/profile identity changed')
    byseq={m['seq']:m['body'] for m in messages};calls={};results=set()
    for record in messages:
        message=record['body'];role=message.get('role')
        if role not in ('system','user','assistant','tool'):raise ManagedOfficeError('Office resume message is invalid')
        if role=='tool':
            cid=message.get('tool_call_id')
            if cid not in calls or cid in results:raise ManagedOfficeError('Office resume tool history is incomplete')
            results.add(cid)
        elif calls.keys()-results:raise ManagedOfficeError('Office resume tool batch is incomplete')
        tool_calls=message.get('tool_calls',[])
        if not isinstance(tool_calls,list):raise ManagedOfficeError('Office resume tool history is invalid')
        for call in tool_calls:
            if not isinstance(call,dict):raise ManagedOfficeError('Office resume tool history is invalid')
            cid=call.get('id')
            if not isinstance(cid,str) or cid in calls:raise ManagedOfficeError('Office resume tool history is invalid')
            calls[cid]=call
    if calls.keys()!=results:raise ManagedOfficeError('Office resume tool batch is incomplete')
    providers=set();tools=set()
    for action in item['actions']:
        message=byseq.get(action['message_seq'])
        if action['state']!='completed' or message is None:raise ManagedOfficeError('Office resume action outcome is unresolved')
        if action['kind']=='provider' and message.get('role')=='assistant':providers.add(action['message_seq'])
        elif action['kind']=='tool' and message.get('role')=='tool' and message.get('tool_call_id')==action['call_id']:tools.add(action['call_id'])
        else:raise ManagedOfficeError('Office resume action receipt differs')
    if tools!=results or providers!={m['seq'] for m in messages if m['body'].get('role')=='assistant'}:
        raise ManagedOfficeError('Office resume lacks authoritative action receipts')
    # Events cannot substitute for action rows. Detect extra orphan starts even
    # if an unrelated later completed status/message exists.
    if sum(e['kind']=='provider_start' for e in events)!=len(providers):raise ManagedOfficeError('Office resume provider boundary is incomplete')
    if sum(e['kind']=='tool_intent' for e in events)!=len(tools):raise ManagedOfficeError('Office resume tool boundary is incomplete')

def _resume_proof(snapshot,session_id,*,enrollment=False):
    parents=[item for item in snapshot if item['session']['id']==session_id]
    if len(parents)!=1:raise ManagedOfficeError('Office resume parent unavailable')
    parent=parents[0];row=parent['session'];events,_=_decoded(parent)
    if row['parent_id'] is not None:raise ManagedOfficeError('Office resume requires the original parent')
    claim=_one(events,'managed.office_claim')
    managed=claim.get('managed')
    if (set(claim)!={'office_id','project','executor','managed'} or not isinstance(managed,dict)
            or set(managed)!={'schema_version','namespace_id','registry_sha256','launch_id','generation'}
            or managed['schema_version']!=1 or claim['executor']!='alpha'
            or not isinstance(claim['project'],str)):
        raise ManagedOfficeError('Office resume claim shape is invalid')
    if _one(events,'managed.scope')!={'scope':'managed_content_copy_only','namespace_id':managed.get('namespace_id'),'registry_sha256':managed.get('registry_sha256'),'project':claim.get('project')}:raise ManagedOfficeError('Office resume managed scope receipt differs')
    pin=_one(events,'managed.office_runtime')
    if pin!={'schema_version':1,'runtime':_resume_runtime()}:raise ManagedOfficeError('Office resume runtime proof missing or changed; no upgrade migration')
    _history_safe(parent,initial=True)
    children={i['session']['id']:i for i in snapshot if i is not parent}
    created={};ended={}
    for e in events:
        if e['kind'] in ('ultra.child_created','ultra.child_result'):
            target=created if e['kind']=='ultra.child_created' else ended
            cid=e['payload'].get('session_id')
            if cid in target or cid not in children:raise ManagedOfficeError('Office resume child membership is ambiguous')
            target[cid]=e['payload']
    if set(created)!=set(children) or set(ended)!=set(children):raise ManagedOfficeError('Office resume child receipt is incomplete')
    for cid,child in children.items():
        token=created[cid].get('token')
        if not isinstance(token,str) or not re.fullmatch('[0-9a-f]{32}',token):raise ManagedOfficeError('Office resume child token invalid')
        namespace=Path(row['root']).parent
        artifact=namespace/'state'/'artifacts'
        roots=(artifact,artifact/session_id/'ultra')
        allowed={base/'ultra'/session_id/token/'worktree' for base in roots}
        expected=Path(child['session']['root'])
        if expected not in allowed or ended[cid].get('worktree')!=str(expected):raise ManagedOfficeError('Office resume child scope differs')
        _history_safe(child)
        if ended[cid].get('status')!='completed':raise ManagedOfficeError('Office resume child outcome is not completed')
    for start,end,key in (('ultra.verification_started','ultra.verification_result','attempt_id'),('ultra.integration_intent','ultra.integration_complete','session_id')):
        starts={};ends={}
        for e in events:
            if e['kind'] not in (start,end):continue
            p=e['payload'];identity=p.get(key)
            target=starts if e['kind']==start else ends
            if not isinstance(identity,str) or identity in target:raise ManagedOfficeError('Office resume receipt is ambiguous')
            target[identity]=p
            if e['kind']==end and end=='ultra.verification_result' and p.get('status') not in ('passed','failed'):
                raise ManagedOfficeError('Office resume verification outcome is uncertain')
        if set(starts)!=set(ends):raise ManagedOfficeError('Office resume effect outcome is uncertain')
        for identity in starts:
            for field in ('session_id','sha256','snapshot_id','contract','child_fingerprint','candidate_sha256'):
                if starts[identity].get(field)!=ends[identity].get(field):raise ManagedOfficeError('Office resume receipt binding differs')
    if enrollment:return claim,None,parent
    seal=_one(events,'managed.office_resume_binding')
    if not isinstance(seal,dict) or set(seal)!={'schema_version','binding','runtime','source_identity','verification_identity'} or seal['schema_version']!=1 or seal['binding']!=claim or seal['runtime']!=pin['runtime']:
        raise ManagedOfficeError('Office resume enrollment is invalid')
    checker=[e['payload'] for e in events if e['kind']=='verification.spec_binding']
    if checker!=([seal['verification_identity']] if seal['verification_identity'] is not None else []):raise ManagedOfficeError('Office resume checker binding differs')
    policies=[e['payload'] for e in events if e['kind']=='execution.policy']
    if not policies or any(p.get('source')!=seal['source_identity'] for p in policies):raise ManagedOfficeError('Office resume source binding differs')
    return claim,seal,parent

@dataclass(frozen=True)
class ManagedOfficeResumeSelection:
    office_path:Path
    profile_path:Path
    session_id:str
    owner_id:str
    generation:str
    _seal:bytes
    @property
    def source_identity(self):return json.loads(self._seal)['source_identity']
    @property
    def verification_identity(self):return json.loads(self._seal)['verification_identity']

def _discover_managed_office_resume(layout,session_id):
    from .sessions import read_office_resume_snapshot
    layout.validate()
    snapshot=read_office_resume_snapshot(layout.state/'sessions.sqlite3',session_id)
    roots=[i['session']['root'] for i in snapshot if i['session']['id']==session_id]
    if roots!=[str(layout.project)]:raise ManagedOfficeError('Office resume original project differs')
    claim,seal,parent=_resume_proof(snapshot,session_id)
    scope=claim.get('managed',{})
    nonce=scope.get('launch_id')
    if not isinstance(nonce,str) or not re.fullmatch('[0-9a-f]{32}',nonce):raise ManagedOfficeError('Office resume launch identity invalid')
    if scope.get('namespace_id')!=layout.namespace_id or scope.get('registry_sha256')!=layout.registry_sha256 or claim.get('project')!=str(layout.project) or parent['session']['root']!=str(layout.project) or parent['session']['agent']!='[unicore] Office '+nonce:
        raise ManagedOfficeError('Office resume original scope differs')
    scope_event=_one(_decoded(parent)[0],'managed.scope')
    if scope_event!={'scope':'managed_content_copy_only','namespace_id':layout.namespace_id,'registry_sha256':layout.registry_sha256,'project':str(layout.project)}:raise ManagedOfficeError('Office resume managed scope receipt differs')
    directory=layout.state/'fresh-office'/nonce
    _,stored=_read(layout,directory/'claim.json')
    if stored!={'session_id':session_id,'binding':claim}:raise ManagedOfficeError('Office resume claim differs')
    return ManagedOfficeResumeSelection(directory/'office.json',directory/'main.json',session_id,claim['office_id'],scope['generation'],_json(seal))

def discover_managed_office_resume(layout,session_id):
    from .sessions import SessionStoreError
    try:return _discover_managed_office_resume(layout,session_id)
    except ManagedOfficeError:raise
    except (SessionStoreError,OSError,ValueError,TypeError,KeyError,RecursionError):
        raise ManagedOfficeError('Office resume proof is unavailable; no state was repaired or replayed') from None


def open_managed_office_resume(layout,selection):
    current=discover_managed_office_resume(layout,selection.session_id)
    if current!=selection:raise ManagedOfficeError('Office resume selection changed')
    return _load_managed_office(layout,selection.office_path,selection.profile_path,resume_session=selection.session_id)

def seal_managed_office_resume(store,session_id,contract,*,verification_identity,source_identity):
    from .sessions import office_resume_snapshot
    if not store.private_files or Path(store.path)!=contract.layout.state/'sessions.sqlite3':raise ManagedOfficeError('Office resume enrollment storage differs')
    with store.lease(session_id),store._lock:
        contract.validate()
        snapshot=office_resume_snapshot(store._db,session_id)
        claim,_,parent=_resume_proof(snapshot,session_id,enrollment=True)
        events,messages=_decoded(parent)
        if parent['session']['root']!=str(contract.layout.project) or json.loads(parent['session']['profile'])!=asdict(contract.profile) or parent['session']['agent']!='[unicore] Office '+contract.nonce:raise ManagedOfficeError('Office resume enrollment session differs')
        if claim!=contract.binding or contract.session_id!=session_id or messages or parent['actions'] or parent['attempts'] or len(snapshot)!=1 or parent['session']['status']!='pending' or any(e['kind']=='managed.office_resume_binding' for e in events):raise ManagedOfficeError('Office resume enrollment requires untouched fresh session')
        checker=[e['payload'] for e in events if e['kind']=='verification.spec_binding']
        policies=[e['payload'] for e in events if e['kind']=='execution.policy']
        if checker!=([verification_identity] if verification_identity is not None else []) or not policies or any(p.get('source')!=source_identity for p in policies):raise ManagedOfficeError('Office resume enrollment source/checker differs')
        store.event(session_id,'managed.office_resume_binding',{'schema_version':1,'binding':claim,'runtime':_resume_runtime(),'source_identity':source_identity,'verification_identity':verification_identity})

@dataclass(frozen=True)
class ManagedOfficeResumeAuthorization:
    contract:ManagedOfficeContract
    session_id:str
    _source:bytes
    _checker:bytes
    @contextmanager
    def guard(self,store,session_id,lease):
        from .sessions import office_resume_snapshot
        from .attempts import assert_lease
        if session_id!=self.session_id or lease.session_id!=session_id or not store.private_files or Path(store.path)!=self.contract.layout.state/'sessions.sqlite3':raise ManagedOfficeError('Office resume session/store differs')
        assert_lease(store,lease)
        self.contract.validate()
        with ExitStack() as locks:
            with store._lock:
                before=office_resume_snapshot(store._db,session_id)
            ids=sorted(i['session']['id'] for i in before if i['session']['id']!=session_id)
            child_leases=[locks.enter_context(store.lease(cid)) for cid in ids]
            with store._lock:
                snapshot=office_resume_snapshot(store._db,session_id)
                if snapshot!=before:raise ManagedOfficeError('Office resume history changed during ownership acquisition')
                if [i['session']['root'] for i in snapshot if i['session']['id']==session_id]!=[str(self.contract.layout.project)]:raise ManagedOfficeError('Office resume original project differs')
                claim,seal,parent=_resume_proof(snapshot,session_id)
                if claim!=self.contract.binding or _json(seal['source_identity'])!=self._source or _json(seal['verification_identity'])!=self._checker or json.loads(parent['session']['profile'])!=asdict(self.contract.profile):raise ManagedOfficeError('Office resume immutable binding differs')
                assert_lease(store,lease)
                for child_lease in child_leases:assert_lease(store,child_lease)
            self.contract.validate()
            with store._lock:
                assert_lease(store,lease)
                for child_lease in child_leases:assert_lease(store,child_lease)
                if office_resume_snapshot(store._db,session_id)!=snapshot:raise ManagedOfficeError("Office resume history changed before dispatch")
            yield

def validate_managed_office_resume(store,session_id,contract,*,verification_identity,source_identity):
    if contract.session_id!=session_id:raise ManagedOfficeError('Office resume claim session differs')
    authorization=ManagedOfficeResumeAuthorization(contract,session_id,_json(source_identity),_json(verification_identity))
    with store.lease(session_id) as lease,authorization.guard(store,session_id,lease):pass
    return authorization

_OFFICE_CODE_DIGEST=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

# Pin at module initialization, never at later factory issuance.
_GUARDED_METHOD_PINS = {name:getattr(ManagedOfficeContract,name) for name in ('validate','read_pinned','provider_factory')}

_GUARDED_DESCRIPTOR_PINS = {name:ManagedOfficeContract.__dict__[name] for name in ('directory','binding')}
_GUARDED_LAYOUT_PINS = {name:getattr(ManagedLayout,name) for name in ('validate','contains')}
