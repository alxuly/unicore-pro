"""Trusted host half of SDK approval protocol; not an authentication boundary.

Use one controller per owned bridge process/attempt. Only feed register() its
private approval channel. Only the actual UI/operator calls decide(); model text
and Claude stdout are never interpreted as approval decisions.
"""
import hashlib
import json
import re
import threading
import time

TOOLS = frozenset(('Read', 'Glob', 'Grep', 'Edit', 'Write', 'Bash'))
FIELDS = frozenset(('type','request_id','tool_name','tool_use_id','input_json','digest','timeout_ms'))

def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result or key in ('__proto__','constructor','prototype'):
            raise ValueError('Duplicate or unsafe key')
        result[key] = value
    return result

class ApprovalController:
    def __init__(self):
        self._pending = {}
        self._seen = set()
        self._closed = False
        self._lock = threading.Lock()

    def register(self, frame):
        """Return immutable display strings, or None. Never return an allow."""
        try:
            if not isinstance(frame, dict) or set(frame) != FIELDS or frame['type'] != 'approval_request':
                return None
            rid, tool, tid, raw = (frame[k] for k in ('request_id','tool_name','tool_use_id','input_json'))
            if not isinstance(rid,str) or not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',rid):return None
            if tool not in TOOLS or not isinstance(tid,str) or not 0<len(tid)<=256 or re.search(r'[\x00-\x1f]',tid):return None
            if not isinstance(raw,str) or len(raw.encode())>32768:return None
            timeout=frame['timeout_ms']
            if type(timeout) is not int or not 1<=timeout<=60000:return None
            def reject_constant(_):raise ValueError('Non-JSON constant')
            parsed=json.loads(raw, object_pairs_hook=_pairs, parse_constant=reject_constant)
            if not isinstance(parsed,dict):return None
            digest=hashlib.sha256((tool+'\0'+tid+'\0'+raw).encode()).hexdigest()
            if frame['digest'] != digest:return None
        except (KeyError,ValueError,TypeError,RecursionError,UnicodeError):
            return None
        with self._lock:
            # Bounded session: refusing new requests at the cap is preferable to
            # discarding replay history. Caller creates a new controller/attempt.
            for expired in [k for k,v in self._pending.items() if time.monotonic()>=v[1]]:
                del self._pending[expired]
            if self._closed or rid in self._seen or len(self._seen)>=4096 or len(self._pending)>=8:return None
            self._seen.add(rid)
            self._pending[rid]=(digest,time.monotonic()+timeout/1000)
        return {'request_id':rid,'tool_name':tool,'tool_use_id':tid,
                'input_json':raw,'digest':digest,'default_allow':False}

    def decide(self, request_id, digest, allow):
        """Single-use explicit host decision for the exact displayed digest."""
        if type(allow) is not bool:return None
        with self._lock:
            pending=self._pending.get(request_id)
            if pending is None:return None
            expected,deadline=pending
            del self._pending[request_id]
            valid=not self._closed and time.monotonic()<deadline and digest==expected
            return {'type':'approval_decision','request_id':request_id,
                    'digest':expected,'allow':allow if valid else False}

    def close(self):
        """Produce explicit denies for all outstanding requests, then seal."""
        with self._lock:
            self._closed=True
            frames=[{'type':'approval_decision','request_id':rid,'digest':p[0],'allow':False}
                    for rid,p in self._pending.items()]
            self._pending.clear()
            return frames
