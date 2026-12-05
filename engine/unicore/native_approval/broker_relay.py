"""Bind owned SDK approval frames to the existing PermissionBroker.

No stdout interpretation. One in-flight request per relay, because the legacy
broker FIFO request helper is not a multiplexed transport. Construct one relay
per owned attempt and close on disconnect/cancel. All events are host-local.
"""
import hashlib
import json
import queue
import threading
import time
from .approval_controller import ApprovalController
from unicore.claude_permissions import PermissionBroker, request_permission

class BrokerApprovalRelay:
    def __init__(self):
        self.controller = ApprovalController()
        self.events = queue.Queue(maxsize=16)
        self._serial = threading.Lock()
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._active = None

    def approve(self, request_id, action_digest, bridge_request_id, bridge_digest, allow):
        """Called ONLY by host UI with the exact event identity and digest."""
        if type(allow) is not bool:return False
        with self._lock:
            a=self._active
            if (self._closed.is_set() or not a or a.get('request_id')!=request_id
                or a.get('action_digest')!=action_digest or a['bridge_request_id']!=bridge_request_id
                or a['bridge_digest']!=bridge_digest):return False
            return a['broker'].approve(request_id,allow)

    def handle(self, frame, cancel=None):
        """Blocking worker entry for a frame from the private owned SDK pipe."""
        cancel=cancel or threading.Event()
        if not self._serial.acquire(blocking=False):return None
        broker=None;worker=None
        try:
            if self._closed.is_set() or cancel.is_set():return None
            display=self.controller.register(frame)
            if display is None:return None
            rid,digest=display['request_id'],display['digest']
            args={'tool_name':display['tool_name'],'input':json.loads(display['input_json'])}
            expected=hashlib.sha256(json.dumps(args,sort_keys=True,allow_nan=False).encode()).hexdigest()
            broker=PermissionBroker(timeout=min(frame['timeout_ms']/1000,60))
            with self._lock:
                self._active={'broker':broker,'bridge_request_id':rid,'bridge_digest':digest}
            result={}
            def request():
                result['decision']=request_permission(broker.path,args)
            worker=threading.Thread(target=request,daemon=True);worker.start()
            deadline=time.monotonic()+min(frame['timeout_ms']/1000,60)
            while worker.is_alive():
                if cancel.is_set() or self._closed.is_set() or time.monotonic()>=deadline:break
                try:kind,data=broker.events.get(timeout=.02)
                except queue.Empty:continue
                if kind=='approval_required':
                    if (data.get('tool_name')!=args['tool_name'] or data.get('input')!=args['input']
                        or data.get('action_digest')!=expected):break
                    with self._lock:
                        if self._closed.is_set():break
                        self._active.update(request_id=data['request_id'],action_digest=expected)
                    event=dict(data,bridge_request_id=rid,bridge_digest=digest,
                               tool_use_id=display['tool_use_id'],input_json=display['input_json'])
                    try:self.events.put_nowait(('approval_required',event))
                    except queue.Full:break
            # close wakes any outstanding broker wait with deny. A prior allow
            # only survives if its exact decision already returned in time.
            if worker.is_alive():
                broker.close();worker.join(2)
            allow=(not worker.is_alive() and not cancel.is_set() and not self._closed.is_set()
                   and time.monotonic()<deadline and result.get('decision')=={'behavior':'allow'})
            response=self.controller.decide(rid,digest,allow)
            try:self.events.put_nowait(('approval_resolved',{'bridge_request_id':rid,'allow':bool(response and response['allow'])}))
            except queue.Full:pass
            return response
        finally:
            with self._lock:self._active=None
            if broker:broker.close()
            if worker:worker.join(2)
            self._serial.release()

    def close(self):
        self._closed.set()
        # handle() owns broker.close to avoid racing its FIFO use/destruction.
        self.controller.close()
