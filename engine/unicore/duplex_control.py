"""Bounded v2 control reader. No control input is a model message."""
import json
import os
import select
import selectors
import threading
import time

from .approval_control import ApprovalError, parse_decision

START_LIMIT = 256 * 1024
CONTROL_LIMIT = 65536


class ControlError(ValueError):
    pass


class DuplexControl:
    def __init__(self, fd, *, binding_id, request_id, session_id, cancel_event, output_fd=None):
        self.fd=fd
        self.ids=dict(binding_id=binding_id,request_id=request_id,session_id=session_id)
        self.cancel=cancel_event
        self.lock=threading.RLock()
        self.changed=threading.Event();self.closed=threading.Event()
        self.phase='start';self.prompt=None;self.pending=None;self.decision=None;self.reason=None
        self.abort_callback=None
        self.output_fd=output_fd
        self.thread=threading.Thread(target=self._read,name='alpha-v2-control',daemon=True)

    def start(self):self.thread.start()

    def fail(self, reason):
        # Must happen before any serialized ledger/controller callback.
        self.cancel.set()
        with self.lock:
            if self.reason is None:self.reason=reason
            self.phase='failed';self.changed.set();callback=self.abort_callback
        if callback is not None:
            try:callback('cancel' if reason=='cancel' else 'timeout' if reason=='timeout' else 'disconnect' if reason=='disconnect' else 'invalid_input')
            except Exception:pass

    def attach(self, session_id, callback):
        with self.lock:
            self.ids['session_id']=session_id;self.abort_callback=callback
            failed=self.reason
        if failed:self.fail(failed)

    def _accept(self, value):
        if not isinstance(value,dict):raise ControlError('Control object required')
        with self.lock:
            ids=dict(self.ids);phase=self.phase
            if type(value.get('schema_version')) is not int or value['schema_version']!=2:
                raise ControlError('Wrong control schema')
            if any(value.get(k)!=v for k,v in ids.items()):raise ControlError('Control identity mismatch')
            kind=value.get('type')
            if kind=='alpha.cancel':
                if set(value)!={'schema_version','type',*ids}:raise ControlError('Malformed cancel')
                # Release lock before abort callback acquires ledger.
                action='cancel'
            elif phase=='start' and kind=='alpha.start':
                if set(value)!={'schema_version','type','prompt',*ids}:raise ControlError('Malformed start')
                prompt=value['prompt']
                if not isinstance(prompt,str) or not prompt.strip() or len(prompt.encode('utf-8'))>65536:
                    raise ControlError('Invalid prompt')
                self.prompt=prompt;self.phase='running';self.changed.set();return
            elif phase=='pending' and kind=='alpha.approval_decision':
                expected={'schema_version','type','binding_id','request_id','session_id','approval_id','call_id','digest','decision'}
                if set(value)!=expected or any(not isinstance(value[k],str) for k in expected-{'schema_version'}):
                    raise ControlError('Malformed decision')
                if value['decision'] not in ('allow','deny') or any(value[k]!=self.pending[k] for k in ('approval_id','call_id','digest')):
                    raise ControlError('Decision mismatch')
                self.decision=value;self.phase='decided';self.changed.set();return
            else:raise ControlError('Unsolicited control frame')
        if action=='cancel':self.fail('cancel')

    def _read(self):
        buffer=bytearray();poller=None
        if self.output_fd is not None and hasattr(select,'poll'):
            poller=select.poll();poller.register(self.output_fd,select.POLLERR|select.POLLHUP|select.POLLNVAL)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.fd,selectors.EVENT_READ)
                while not self.closed.is_set() and not self.cancel.is_set():
                    if poller and poller.poll(0):self.fail('output_closed');return
                    if not selector.select(0.05):continue
                    with self.lock:limit=START_LIMIT if self.phase=='start' else CONTROL_LIMIT
                    chunk=os.read(self.fd,min(4096,limit+1-len(buffer)))
                    if not chunk:self.fail('disconnect');return
                    buffer.extend(chunk)
                    if buffer.count(b'\n')>1:raise ControlError('Batched unsolicited control frames')
                    while b'\n' in buffer:
                        line,_,tail=buffer.partition(b'\n');buffer=bytearray(tail)
                        if len(line)+1>limit:raise ControlError('Frame too large')
                        # Start permits a larger frame but uses the same strict parser.
                        if limit==START_LIMIT:
                            def unique(items):
                                result={}
                                for k,v in items:
                                    if k in result:raise ControlError('Duplicate key')
                                    result[k]=v
                                return result
                            value=json.loads(line.decode('utf-8'),object_pairs_hook=unique,parse_constant=lambda _:(_ for _ in ()).throw(ControlError('Nonfinite JSON')))
                        else:value=parse_decision(bytes(line)+b'\n')
                        self._accept(value)
                        if self.cancel.is_set():return
                        limit=CONTROL_LIMIT
                    if len(buffer)>=limit:raise ControlError('Frame too large')
        except (ValueError,TypeError,OSError,RecursionError):
            self.fail('invalid_input')

    def wait_start(self, timeout=30):
        deadline=time.monotonic()+timeout
        while True:
            with self.lock:
                if self.reason:raise ControlError(self.reason)
                if self.prompt is not None:return self.prompt
                self.changed.clear()
            if self.cancel.is_set():raise ControlError('cancel')
            if time.monotonic()>=deadline:self.fail('timeout');raise ControlError('timeout')
            self.changed.wait(min(0.05,max(0,deadline-time.monotonic())))

    def arm(self, request):
        with self.lock:
            if self.phase!='running' or self.cancel.is_set():raise ControlError('No active control stream')
            self.pending=request;self.decision=None;self.phase='pending';self.changed.clear()

    def wait_decision(self, timeout):
        deadline=time.monotonic()+timeout
        while True:
            with self.lock:
                if self.reason or self.cancel.is_set():raise ControlError(self.reason or 'cancel')
                if self.decision is not None:
                    decision=self.decision;self.decision=None
                    # Keep decided until executor explicitly finishes handling it.
                    return decision
                self.changed.clear()
            if time.monotonic()>=deadline:self.fail('timeout');raise ControlError('timeout')
            self.changed.wait(min(0.05,max(0,deadline-time.monotonic())))

    def finish_decision(self):
        with self.lock:
            if self.reason or self.cancel.is_set():raise ControlError(self.reason or 'cancel')
            self.phase='running';self.pending=None

    def close(self):
        self.closed.set();self.changed.set()
        if self.thread.is_alive() and threading.current_thread()!=self.thread:self.thread.join(timeout=0.2)
