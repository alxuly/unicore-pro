"""Owned approval channel adapted to the existing ExecutionEvent/approve UI API.

No task execution or production-gate bypass. Caller must pass an owned private
socket, never stdout/model text. UI decisions bind to events actually delivered
by this session; retired/undelivered IDs cannot be approved.
"""
import queue
import threading
from ..executors import ExecutionEvent
from .broker_relay import BrokerApprovalRelay
from .private_channel import serve_approval_socket


class NativeApprovalHost:
    def __init__(self, task_id, owned_socket, cancel=None):
        self.task_id=task_id
        self.cancel=cancel or threading.Event()
        self.relay=BrokerApprovalRelay()
        self._delivered={}
        self._lock=threading.Lock()
        self._thread=threading.Thread(target=serve_approval_socket,
            args=(owned_socket,self.relay,self.cancel),daemon=True)
        self._thread.start()

    def next_event(self, timeout=.1):
        kind,data=self.relay.events.get(timeout=timeout)
        with self._lock:
            if kind=='approval_required':
                self._delivered[data['request_id']]=dict(data)
            elif kind=='approval_resolved':
                for key in [k for k,v in self._delivered.items()
                            if v['bridge_request_id']==data['bridge_request_id']]:
                    del self._delivered[key]
        return ExecutionEvent(self.task_id,kind,data)

    def approve(self, request_id, allow):
        if type(allow) is not bool or self.cancel.is_set():return False
        with self._lock:
            event=self._delivered.pop(request_id,None)
        if event is None:return False
        return self.relay.approve(request_id,event['action_digest'],
            event['bridge_request_id'],event['bridge_digest'],allow)

    def close(self):
        self.cancel.set();self.relay.close();self._thread.join(3)
        with self._lock:self._delivered.clear()
        return not self._thread.is_alive()
