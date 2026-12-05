"""Experimental supervised draft-only bridge. OS isolation is the supervisor's duty.

Only a newly created private output directory is read/written. No source project,
commands, edits, automatic review, merge or copy-back is exposed.
"""
from . import platform_compat
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import signal
import select
import time
import stat
import sys
import threading

from .approval_control import ApprovalError, ApprovalLedger, CreateOnlyController, canonical
from .config import load_profile
from .duplex_control import ControlError, DuplexControl
from .engine import Agent, ToolExecutionContext
from .machine import Events, MachineError, ReadOnlyTools, _ID, _SESSION, launch_lock, MAX_RESULT_BYTES
from .commands import is_recognized_local_command
from .provider import ChatCompletionsProvider
from .sessions import SessionStore, validate_private_directory

APPROVAL_TIMEOUT = 60


class V2Events(Events):
    def __init__(self,*args,cancel_event,**kwargs):
        super().__init__(*args,**kwargs);self.cancel=cancel_event
        self.output_fd=self.stream.fileno();self.was_blocking=os.get_blocking(self.output_fd)
        os.set_blocking(self.output_fd,False);self.output_broken=False

    def line(self,kind,**payload):
        value=json.loads(super().line(kind,**payload));value['schema_version']=2
        return json.dumps(value,ensure_ascii=True,allow_nan=False)+'\n'

    def emit(self,kind,**payload):
        if self.output_broken:return
        data=self.line(kind,**payload).encode('utf-8')
        if len(data)>256*1024:raise MachineError('event_too_large','Draft event exceeds wire limit.')
        terminal=kind in ('error','cancelled')
        offset=0;deadline=time.monotonic()+(0.1 if terminal else 5)
        try:
            while offset<len(data):
                if (self.cancel.is_set() and not terminal) or time.monotonic()>=deadline:
                    self.output_broken=True;self.cancel.set();raise ControlError('output_backpressure')
                try:
                    count=os.write(self.output_fd,data[offset:])
                    if count<=0:raise BrokenPipeError()
                    offset+=count
                except BlockingIOError:
                    select.select([], [self.output_fd], [], 0.02)
            self.sequence+=1
        except (BrokenPipeError,OSError):
            self.output_broken=True;self.cancel.set();raise

    def restore(self):
        try:os.set_blocking(self.output_fd,self.was_blocking)
        except OSError:pass


def safe_preview_text(value):
    return isinstance(value,str) and not any((ord(c)<32 and c not in '\n\t') or 127<=ord(c)<=159 or 0x202a<=ord(c)<=0x202e or 0x2066<=ord(c)<=0x2069 for c in value)


def verified_receipts(controller):
    """Authority is durable completed ledger PLUS actual complete flat inventory."""
    ledger=controller.ledger
    with ledger.lock:
        rows=ledger.db.execute('SELECT request,state,result FROM approvals WHERE session_id=? ORDER BY rowid',(controller.ids['session_id'],)).fetchall()
    receipts=[];expected=set()
    for raw,state,result_raw in rows:
        if state in ('consumed','uncertain','pending','decided'):
            raise MachineError('uncertain_outcome','Unresolved draft outcome; inspect without replay.')
        if state!='completed':continue
        request=json.loads(raw);result=json.loads(result_raw)
        path=request['preview']['path'];content=request['preview']['content'].encode('utf-8')
        if '/' in path or '\\' in path or path in expected or result!={'path':path,'bytes':len(content)}:
            raise MachineError('artifact_mismatch','Durable draft receipt is inconsistent.')
        fd=os.open(path,os.O_RDONLY|platform_compat.O_NOFOLLOW|platform_compat.O_NONBLOCK,dir_fd=controller.root_fd)
        try:
            before=os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size!=len(content):
                raise MachineError('artifact_mismatch','Artifact is not the approved private regular file.')
            actual=os.read(fd,16385)
            after=os.fstat(fd)
            if actual!=content or (before.st_ino,before.st_size,before.st_mtime_ns)!=(after.st_ino,after.st_size,after.st_mtime_ns):
                raise MachineError('artifact_mismatch','Artifact content changed.')
            named=os.stat(path,dir_fd=controller.root_fd,follow_symlinks=False)
            if (named.st_dev,named.st_ino)!=(after.st_dev,after.st_ino):
                raise MachineError('artifact_mismatch','Artifact identity changed.')
            receipts.append(dict(approval_id=request['approval_id'],call_id=request['call_id'],path=path,bytes=len(actual),sha256=hashlib.sha256(actual).hexdigest()))
            expected.add(path)
        finally:os.close(fd)
    if set(os.listdir(controller.root_fd))!=expected:
        raise MachineError('artifact_mismatch','Unexpected draft output inventory.')
    named=controller.root.stat()
    if [named.st_dev,named.st_ino]!=controller.root_identity or controller.root.is_symlink():
        raise MachineError('artifact_mismatch','Output root identity changed.')
    return receipts


def assert_resumable_history(session, history):
    pending=set()
    if any(event['kind']=='tool_uncertain' for event in history):
        raise MachineError('uncertain_outcome','Prior tool outcome remains uncertain; no automatic replay.')
    for message in session['messages']:
        if message.get('role')=='assistant':
            pending.update(call.get('id') for call in message.get('tool_calls',[]))
        elif message.get('role')=='tool':pending.discard(message.get('tool_call_id'))
    if pending:raise MachineError('uncertain_outcome','Interrupted tool batch requires inspection before any further execution.')


class DraftTools:
    def __init__(self,root,controller,control,events,cancel):
        self.reads=ReadOnlyTools(root,artifacts=None,cancel_event=cancel)
        self.controller=controller;self.control=control;self.events=events;self.cancel=cancel
        self.created_ids=[]

    def schemas(self):
        schema={'type':'function','function':{'name':'write_file','description':'Propose a new draft UTF-8 file in the empty output directory. Exact GUI approval required; never overwrites. No source files are accessible.',
            'parameters':{'type':'object','properties':{'path':{'type':'string','minLength':1,'maxLength':1024},'content':{'type':'string','maxLength':16384}},'required':['path','content'],'additionalProperties':False}}}
        return self.reads.schemas()+[schema]

    def execute(self,name,args):
        return self.reads.execute(name,args)

    def execute_context(self,context,name,args):
        if not isinstance(context,ToolExecutionContext) or context.session_id!=self.controller.ids['session_id']:
            raise ApprovalError('Tool context mismatch')
        if name!='write_file':return self.reads.execute(name,args)
        try:
            if (not isinstance(args,dict) or set(args)!={'path','content'} or not all(safe_preview_text(args[k]) for k in args)
                    or any(c in args['path'] for c in ('\n','\t','/','\\'))):
                raise ApprovalError('Unsafe or invalid exact preview')
            if self.events.secret and any(self.events.secret in value for value in (args['path'],args['content'],context.call_id)):
                raise ApprovalError('Exact preview cannot contain configured credentials')
            request=self.controller.prepare(context.call_id,args['path'],args['content'],timeout=APPROVAL_TIMEOUT)
            pre_digest={k:v for k,v in request.items() if k!='digest'}
            payload=dict(approval=request,approval_canonical_json=canonical(pre_digest))
            if len(self.events.line('approval_requested',**payload).encode('utf-8'))>65536:
                self.controller.abort('invalid_input');raise ApprovalError('Full preview envelope exceeds limit')
            self.control.arm(request)
            self.events.emit('approval_requested',**payload)
            decision=self.control.wait_decision(APPROVAL_TIMEOUT)
            accepted=self.controller.decide(decision)
            if not accepted or decision['decision']!='allow':
                self.control.finish_decision()
                return json.dumps({'ok':False,'error':{'code':'permission_denied','message':'Draft creation was not approved.'}})
            if self.cancel.is_set():raise ControlError('cancel')
            result=self.controller.consume_and_create(request['approval_id'])
            entry=next(row for row in verified_receipts(self.controller) if row['approval_id']==request['approval_id'])
            self.created_ids.append(request['approval_id'])
            self.events.emit('created',**entry)
            self.control.finish_decision()
            return json.dumps(dict(ok=True,**result))
        except (ApprovalError,ControlError):
            # Abort state is terminal. Never retry an uncertain creation automatically.
            if self.cancel.is_set() or self.controller.revoked:raise
            return json.dumps({'ok':False,'error':{'code':'approval_rejected','message':'Exact create-only approval or precondition was rejected.'}})


def run_machine_v2(args):
    cancel=threading.Event();events=V2Events(args.request_id,args.binding_id,cancel_event=cancel)
    control=None;controller=None;ledger=None;store=None;previous={};stop_signal=[None]
    try:
        if not args.supervised_draft:raise MachineError('supervisor_required','Experimental drafts require an isolated supervisor; no standalone writable project launch.')
        if os.name!='posix':raise MachineError('unsupported_host','Supervised draft bridge requires POSIX isolation.')
        if not all(_ID.fullmatch(v) for v in (args.request_id,args.binding_id)) or (args.session_id is not None and not _SESSION.fullmatch(args.session_id)):
            raise MachineError('invalid_identity','Invalid task, attempt or exact session identity.')
        def stop(signum,frame):
            stop_signal[0]=signum;cancel.set();raise KeyboardInterrupt()
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT,signal.SIGTERM):previous[signum]=signal.getsignal(signum);signal.signal(signum,stop)
        for path in (args.output_root,args.config,args.state_dir):
            if not path.is_absolute():raise MachineError('invalid_path','Paths must be absolute.')
        root=args.output_root.resolve(strict=True);state=args.state_dir.resolve()
        if args.output_root!=root:raise MachineError('invalid_root','Canonical output directory required.')
        if state==root or state in root.parents or root in state.parents:raise MachineError('invalid_state','State and output directory must be disjoint.')
        validate_private_directory(root)
        if args.session_id is None and any(root.iterdir()):raise MachineError('invalid_root','A new draft session requires an empty supervisor-created output directory.')
        profile=load_profile(args.config.resolve(strict=True));events.secret=os.environ.get(profile.api_key_env,'') if profile.api_key_env else ''
        if events.secret and any(events.secret==v or (len(events.secret)>=8 and events.secret in v) for v in (args.binding_id,args.request_id,str(root))):
            events.request_id=events.binding_id=None;raise MachineError('invalid_identity','Identities must not contain configured credentials.')
        control=DuplexControl(sys.stdin.fileno(),binding_id=args.binding_id,request_id=args.request_id,session_id=args.session_id,cancel_event=cancel,output_fd=sys.stdout.fileno())
        control.start();prompt=control.wait_start()
        if is_recognized_local_command(prompt):
            raise MachineError('unsupported_local_command', 'Local slash commands require interactive chat; no task was sent and permissions are unchanged.')
        state.mkdir(mode=0o700,parents=True,exist_ok=True)
        with launch_lock(state),SessionStore(state/'sessions.sqlite3',private_files=True) as store:
            binding=dict(schema_version=2,binding_id=args.binding_id,mode='create_only_draft',root_identity=[root.stat().st_dev,root.stat().st_ino])
            if args.session_id:
                session=store.load(args.session_id);history=store.events(args.session_id)
                if session['agent']!='AlphaMachineV2' or session['parent_id'] is not None or session['root']!=str(root) or session['profile']!=asdict(profile):
                    raise MachineError('binding_mismatch','Resume requires the exact V2 draft session, output root and profile.')
                if not any(e['kind']=='machine_v2_binding' and e['payload']==binding for e in history):raise MachineError('binding_mismatch','Draft identity changed.')
                if any(e['kind']=='machine_v2_request' and e['payload'].get('request_id')==args.request_id for e in history):raise MachineError('duplicate_request','Attempt was already used; never replay it.')
                assert_resumable_history(session,history)
                events.session_id=args.session_id
                events.known_calls={call['id']:call.get('function',{}).get('name','unknown') for message in session['messages'] if message.get('role')=='assistant' for call in message.get('tool_calls',[]) if isinstance(call,dict) and isinstance(call.get('id'),str)}
            else:
                events.session_id=store.create(root,asdict(profile),agent='AlphaMachineV2');store.event(events.session_id,'machine_v2_binding',binding)
            store.event(events.session_id,'machine_v2_request',dict(request_id=args.request_id))
            try:
                ledger=ApprovalLedger(state/'approvals.sqlite3')
                controller=CreateOnlyController(root,ledger,binding_id=args.binding_id,request_id=args.request_id,session_id=events.session_id,disposable=True,cancel_event=cancel)
                control.attach(events.session_id,controller.abort)
                prior=verified_receipts(controller)
                events.emit('session',output_root=str(root),mode='create_only_draft',resumed=args.session_id is not None,prior_artifacts=prior)
                tools=DraftTools(root,controller,control,events,cancel)
                agent=Agent(ChatCompletionsProvider(profile,cancel_event=cancel),tools,store,events.session_id,
                            cancel_event=cancel,max_turns=args.max_turns,on_event=events.event,tool_executor=tools.execute_context)
                result=agent.run(prompt);events.text(flush=True)
                if cancel.is_set():raise ControlError(control.reason or 'cancel')
                receipts=verified_receipts(controller)
                current_ids=[json.loads(row[0])['approval_id'] for row in ledger.db.execute("SELECT request FROM approvals WHERE session_id=? AND state='completed'",(events.session_id,)) if json.loads(row[0])['request_id']==args.request_id]
                payload=dict(text=result,created_artifacts=receipts,created_this_attempt=current_ids,status='artifact_ready' if receipts else 'no_artifacts')
                if len(result.encode('utf-8'))>MAX_RESULT_BYTES or len(events.safe(result).encode('utf-8'))>MAX_RESULT_BYTES or not events.fits('result',**payload):raise MachineError('result_too_large','Final draft response exceeds the result limit.')
                events.emit('result',**payload);return 0
            except BaseException:
                store.record(events.session_id,kind='machine_v2_failed',payload={'request_id':args.request_id},status='cancelled' if cancel.is_set() else 'failed')
                raise
            finally:
                if control:control.close()
                if controller:controller.close();controller=None
                if ledger:ledger.close();ledger=None
    except KeyboardInterrupt:
        cancel.set();events.pending_text=''
        try:events.emit('cancelled',reason='sigterm' if stop_signal[0]==signal.SIGTERM else 'sigint' if stop_signal[0] else 'control_cancel')
        except (BrokenPipeError,OSError,ControlError):pass
        return 143 if stop_signal[0]==signal.SIGTERM else 130
    except Exception as exc:
        cancel.set();events.pending_text=''
        code=exc.code if isinstance(exc,MachineError) else 'control_failed' if isinstance(exc,ControlError) else 'execution_failed'
        try:events.emit('error',code=code,message='Supervised draft request failed; no automatic replay. Inspect private state and any artifacts.')
        except (BrokenPipeError,OSError,ControlError):pass
        return 1
    finally:
        if control:control.close()
        if controller:controller.close()
        if ledger:ledger.close()
        events.restore()
        for signum,handler in previous.items():signal.signal(signum,handler)
