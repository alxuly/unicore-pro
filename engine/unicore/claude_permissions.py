"""Local single-use permission broker and stdio MCP server for Claude Code.

Transport is private to the current user, not a boundary against same-UID
malware. The model cannot decide approvals. No default approval or replay.
"""
import json
import hashlib
import re
import os
from pathlib import Path
import queue
import select
import sys
import tempfile
import threading
import time
import uuid

LIMIT = 128 * 1024
TOOLS = frozenset(('Read', 'Glob', 'Grep', 'Edit', 'Write', 'Bash'))


def read_frame(stream):
    line = stream.readline(LIMIT + 1)
    if not line or len(line) > LIMIT or not line.endswith(b'\n'):
        raise ValueError('Invalid or oversized frame')
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError('Expected object')
    return value


def write_frame(stream, value):
    payload = json.dumps(value, ensure_ascii=True, allow_nan=False).encode() + b'\n'
    if len(payload) > LIMIT:
        raise ValueError('Oversized frame')
    stream.write(payload)
    stream.flush()


def contains_secret(value):
    """Conservative UX guard, not a complete secret scanner. Never auto-redact
    an approvable action: if redaction is needed, deny the entire request."""
    if isinstance(value, dict):
        return any(re.search(r'(password|secret|api[_-]?key|access[_-]?token|authorization)', str(k), re.I)
                   or contains_secret(v) for k, v in value.items())
    if isinstance(value, list):
        return any(contains_secret(v) for v in value)
    if isinstance(value, str):
        return bool(re.search(r'(?:sk-[A-Za-z0-9_-]{12,}|Bearer\s+\S+|(?:PASSWORD|TOKEN|API_KEY|SECRET)\s*=\s*[^\s]+)', value, re.I))
    return False


def fifo_write(fd, value, deadline):
    payload = json.dumps(value, ensure_ascii=True, allow_nan=False).encode() + b'\n'
    if len(payload) > LIMIT:
        raise ValueError('Oversized frame')
    while payload:
        if time.monotonic() >= deadline:
            raise ValueError('Transport timeout')
        if select.select([], [fd], [], .05)[1]:
            payload = payload[os.write(fd, payload):]


def fifo_read(fd, buffer, deadline, stop=None):
    while b'\n' not in buffer:
        if (stop and stop.is_set()) or time.monotonic() >= deadline:
            raise ValueError('Transport timeout')
        if select.select([fd], [], [], .05)[0]:
            buffer += os.read(fd, 65536)
            if len(buffer) > LIMIT:
                raise ValueError('Oversized frame')
    line, rest = buffer.split(b'\n', 1)
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError('Expected object')
    return value, rest


class PermissionBroker:
    def __init__(self, timeout=60):
        self.timeout = timeout
        self.events = queue.Queue(maxsize=16)
        self._pending = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._tmp = tempfile.TemporaryDirectory(prefix='uc-perm-')
        self.path = self._tmp.name
        self._fds = []
        try:
            for name in ('requests', 'responses'):
                path = str(Path(self.path) / name)
                os.mkfifo(path, 0o600)
                self._fds.append(os.open(path, os.O_RDWR | os.O_NONBLOCK))
        except OSError:
            for fd in self._fds:
                os.close(fd)
            self._tmp.cleanup()
            raise
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def approve(self, request_id, allow):
        if type(allow) is not bool:
            return False
        with self._lock:
            pending = self._pending.get(request_id)
            if (pending is None or pending['decision'] is not None or
                    time.monotonic() >= pending['deadline'] or self._stop.is_set()):
                return False
            pending['decision'] = allow
            pending['ready'].set()
            return True

    def _serve(self):
        buffer = b''
        while not self._stop.is_set():
            nonce = None
            try:
                request, buffer = fifo_read(self._fds[0], buffer, time.monotonic()+3600, self._stop)
                nonce = request.pop('nonce', None)
                if not isinstance(nonce, str) or str(uuid.UUID(nonce)) != nonce:
                    raise ValueError('Invalid correlation')
                if set(request) != {'tool_name', 'input'} or request['tool_name'] not in TOOLS or not isinstance(request['input'], dict):
                    raise ValueError('Invalid permission request')
                if contains_secret(request['input']):
                    raise ValueError('Sensitive arguments require separate review')
                digest = hashlib.sha256(json.dumps(request, sort_keys=True, allow_nan=False).encode()).hexdigest()
                ident = str(uuid.uuid4())
                deadline = time.monotonic() + self.timeout
                pending = {'decision': None, 'ready': threading.Event(), 'deadline': deadline}
                with self._lock:
                    self._pending[ident] = pending
                self.events.put_nowait(('approval_required', dict(request, request_id=ident,
                    timeout_seconds=self.timeout, action_digest=digest)))
                while not pending['ready'].wait(.05):
                    if self._stop.is_set() or time.monotonic() >= deadline:
                        break
                with self._lock:
                    allow = (pending['decision'] is True and not self._stop.is_set()
                             and time.monotonic() < deadline)
                    self._pending.pop(ident, None)
                decision = {'behavior': 'allow'} if allow else {'behavior': 'deny', 'message': 'Not approved by [unicore] host'}
                fifo_write(self._fds[1], {'nonce':nonce, 'decision':decision}, time.monotonic()+1)
                self.events.put_nowait(('approval_resolved', {'request_id': ident, 'allow': allow}))
            except (ValueError, OSError, queue.Full, TypeError):
                if nonce:
                    try:
                        fifo_write(self._fds[1], {'nonce':nonce, 'decision':{'behavior':'deny','message':'Invalid or unavailable approval channel'}}, time.monotonic()+1)
                    except (OSError, ValueError):
                        pass
                with self._lock:
                    self._pending.clear()
                # Corrupt transport fails closed rather than trying to resync.
                if not nonce:
                    return

    def close(self):
        if self._stop.is_set():
            return
        self._stop.set()
        with self._lock:
            for value in self._pending.values():
                value['ready'].set()
        self._thread.join(3)
        for fd in self._fds:
            os.close(fd)
        self._tmp.cleanup()


def request_permission(path, args):
    deny = {'behavior': 'deny', 'message': 'Approval unavailable'}
    if not isinstance(args, dict) or not isinstance(args.get('input'), dict) or args.get('tool_name') not in TOOLS:
        return deny
    fds = []
    try:
        for name in ('requests', 'responses'):
            fds.append(os.open(str(Path(path) / name), os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW))
        nonce = str(uuid.uuid4())
        deadline = time.monotonic()+65
        fifo_write(fds[0], {'nonce':nonce, 'tool_name':args['tool_name'], 'input':args['input']}, deadline)
        buffer = b''
        while time.monotonic() < deadline:
            result, buffer = fifo_read(fds[1], buffer, deadline)
            if result.get('nonce') != nonce:
                continue
            if result.get('decision') == {'behavior':'allow'}:
                return result['decision']
            return deny
    except (OSError, ValueError, TypeError):
        pass
    finally:
        for fd in fds:
            os.close(fd)
    return deny


def mcp_main(path):
    # MCP stdio uses newline-delimited JSON-RPC. Never write diagnostics to stdout.
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    while True:
        try:
            msg = read_frame(source)
        except (ValueError, OSError):
            return
        ident = msg.get('id')
        if ident is None:
            continue
        method = msg.get('method')
        if method == 'initialize':
            result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'unicore-permissions', 'version': '1.0.0'}}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            result = {'tools': [{'name': 'approve', 'description': 'Ask the [unicore] host to approve one exact tool call',
                'inputSchema': {'type': 'object', 'properties': {
                    'tool_name': {'type': 'string'}, 'input': {'type': 'object'},
                    'tool_use_id': {'type': 'string'}}, 'required': ['tool_name', 'input']}}]}
        elif method == 'tools/call' and msg.get('params', {}).get('name') == 'approve':
            decision = request_permission(path, msg['params'].get('arguments'))
            result = {'content': [{'type': 'text', 'text': json.dumps(decision)}]}
        else:
            write_frame(sink, {'jsonrpc': '2.0', 'id': ident,
                              'error': {'code': -32601, 'message': 'Unsupported method'}})
            continue
        write_frame(sink, {'jsonrpc': '2.0', 'id': ident, 'result': result})


if __name__ == '__main__':
    if len(sys.argv) == 2:
        mcp_main(sys.argv[1])
