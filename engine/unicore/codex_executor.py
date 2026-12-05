"""Offline Codex app-server v2 executor candidate. Production is fail-closed.

No subprocess, credentials, filesystem session discovery, or network transport.
The private protocol runner is exercised only by synthetic test transports.
"""
import json
import math
import threading
import time
from pathlib import Path
from .executors import ExecutionEvent, NativeSession


class ProtocolError(ValueError):
    pass


REQUIRED_METHODS = frozenset(('initialize', 'thread/start', 'thread/resume',
                              'turn/start', 'turn/interrupt'))


def detect_schema_methods(schema):
    """Inspect generated JSON schema; initialize is NOT capability negotiation.

    This reports method presence only, not field compatibility or security.
    Schema must be generated/reviewed for the exact binary before deployment.
    """
    methods = set()
    def visit(node, depth=0):
        if depth > 64:
            raise ProtocolError('Schema depth limit')
        if isinstance(node, dict):
            properties = node.get('properties', {})
            if not isinstance(properties, dict):
                raise ProtocolError('Malformed schema properties')
            prop = properties.get('method', {})
            if not isinstance(prop, dict):
                raise ProtocolError('Malformed method schema')
            if isinstance(prop, dict):
                if isinstance(prop.get('const'), str):
                    methods.add(prop['const'])
                values = prop.get('enum', [])
                if not isinstance(values, list):
                    raise ProtocolError('Malformed method enum')
                methods.update(x for x in values if isinstance(x, str))
            for value in node.values():
                visit(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                visit(value, depth + 1)
    try:
        if not isinstance(schema, dict):
            raise ProtocolError('Expected schema object')
        visit(schema)
    except (AttributeError, TypeError, RecursionError):
        raise ProtocolError('Malformed schema') from None
    return frozenset(methods)


class CodexExecutor:
    name = 'codex-app-server'
    MAX_FRAME = 1024 * 1024
    MAX_TOTAL = 16 * 1024 * 1024

    def __init__(self):
        self._lock = threading.Lock()
        self._issued = set()

    def run(self, task, cancel):
        # Deliberately no transport injection or enable flag on production API.
        yield ExecutionEvent(task.task_id, 'blocked', {'reason':
            'Codex disabled: native auth, effective configuration, isolation and exact binary schema not verified'})

    def _run_fixture(self, task, cancel, transport, methods):
        """OFFLINE ONLY: transport.send(dict), recv(timeout)->bytes|None, close().

        recv must be bounded, return one newline-free JSON frame, raise EOFError
        on disconnect. All permission requests are denied in this candidate.
        """
        event = lambda kind, **data: ExecutionEvent(task.task_id, kind, data)
        if not self._lock.acquire(False):
            yield event('blocked', reason='Executor is already running')
            return
        thread = turn = None
        started = False
        try:
            project = str(Path(task.project).resolve(strict=True))
            if (not Path(project).is_dir() or project != task.trusted_project or
                not task.task_id or not task.prompt or len(task.prompt) > self.MAX_FRAME // 2 or
                not math.isfinite(task.timeout) or not 0 < task.timeout <= 3600):
                raise ProtocolError('Invalid task/project trust/timeout')
            if not REQUIRED_METHODS <= methods:
                raise ProtocolError('Required app-server schema methods absent')
            if task.resume and (task.resume not in self._issued or
                task.resume.executor != self.name or task.resume.project != project):
                raise ProtocolError('Resume requires completed native session bound to this executor and project')
            if cancel.is_set():
                yield event('cancelled', uncertain=False)
                return
            deadline = time.monotonic() + task.timeout
            pending = {1: 'initialize'}
            sequence = 1
            total = 0
            interrupted = False
            seen_server_ids = set()
            def request(method, params):
                nonlocal sequence
                sequence += 1
                pending[sequence] = method
                transport.send({'id': sequence, 'method': method, 'params': params})
            transport.send({'id': 1, 'method': 'initialize', 'params': {
                'clientInfo': {'name': 'unicore', 'title': '[unicore]', 'version': '0.1.0'},
                'capabilities': {'experimentalApi': False}}})
            while True:
                if cancel.is_set() or time.monotonic() >= deadline:
                    if thread and turn and not interrupted:
                        request('turn/interrupt', {'threadId': thread, 'turnId': turn})
                        interrupted = True
                        deadline = time.monotonic() + 0.2
                    elif not interrupted or time.monotonic() >= deadline:
                        yield event('cancelled' if cancel.is_set() else 'timeout', uncertain=started)
                        return
                raw = transport.recv(0.02)
                if raw is None:
                    continue
                if not isinstance(raw, bytes) or len(raw) > self.MAX_FRAME:
                    raise ProtocolError('Frame limit/type')
                total += len(raw)
                if total > self.MAX_TOTAL:
                    raise ProtocolError('Output limit')
                try:
                    msg = json.loads(raw)
                except (UnicodeError, ValueError, RecursionError):
                    raise ProtocolError('Malformed JSON frame') from None
                if not isinstance(msg, dict):
                    raise ProtocolError('Expected object')
                method = msg.get('method')
                if method is None:
                    ident = msg.get('id')
                    if type(ident) is not int or ident not in pending:
                        raise ProtocolError('Unmatched response')
                    operation = pending.pop(ident)
                    if 'error' in msg or not isinstance(msg.get('result'), dict):
                        raise ProtocolError('App-server rejected request')
                    result = msg['result']
                    if operation == 'initialize':
                        if not isinstance(result.get('userAgent'), str) or not result['userAgent']:
                            raise ProtocolError('Invalid initialize response')
                        transport.send({'method': 'initialized', 'params': {}})
                        params = {'cwd': project, 'approvalPolicy': 'untrusted', 'sandbox': 'read-only'}
                        if task.resume:
                            params['threadId'] = task.resume.session_id
                        request('thread/resume' if task.resume else 'thread/start', params)
                    elif operation in ('thread/start', 'thread/resume'):
                        obj = result.get('thread', {})
                        thread = self._id(obj.get('id'))
                        if task.resume and thread != task.resume.session_id:
                            raise ProtocolError('Resume thread mismatch')
                        if obj.get('cwd') != project:
                            raise ProtocolError('Server project mismatch')
                        request('turn/start', {'threadId': thread, 'input': [{'type': 'text', 'text': task.prompt}],
                            'cwd': project, 'approvalPolicy': 'untrusted',
                            'sandboxPolicy': {'type': 'readOnly', 'access': {'type': 'restricted',
                                'includePlatformDefaults': True, 'readableRoots': [project]}}})
                        started = True
                    elif operation == 'turn/start':
                        returned_turn = self._id(result.get('turn', {}).get('id'))
                        if turn is not None and turn != returned_turn:
                            raise ProtocolError('Turn response mismatch')
                        turn = returned_turn
                        yield event('started', executor=self.name, session_id=thread, turn_id=turn)
                    continue
                params = msg.get('params')
                if not isinstance(params, dict):
                    raise ProtocolError('Invalid notification params')
                if 'id' in msg:
                    ident = msg['id']
                    if type(ident) not in (int, str) or ident in seen_server_ids:
                        raise ProtocolError('Duplicate/invalid server request')
                    seen_server_ids.add(ident)
                    bound = thread and turn and params.get('threadId') == thread and params.get('turnId') == turn
                    if bound and method in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
                        transport.send({'id': ident, 'result': {'decision': 'decline'}})
                    elif bound and method == 'item/permissions/requestApproval':
                        transport.send({'id': ident, 'result': {'permissions': {}, 'scope': 'turn'}})
                    else:
                        transport.send({'id': ident, 'error': {'code': -32601, 'message': 'Unsupported or unbound request'}})
                    yield event('permission_denied', method=method, reason='Offline candidate never grants authority')
                    continue
                if method in ('thread/started', 'serverRequest/resolved'):
                    continue
                if not thread or params.get('threadId') != thread:
                    raise ProtocolError('Unbound event thread')
                event_turn = params.get('turnId', params.get('turn', {}).get('id'))
                if method == 'turn/started' and turn is None and 'turn/start' in pending.values():
                    turn = self._id(event_turn)
                if not turn or event_turn != turn:
                    raise ProtocolError('Unbound event turn')
                if method == 'turn/completed':
                    status = params.get('turn', {}).get('status')
                    if status not in ('completed', 'interrupted', 'failed'):
                        raise ProtocolError('Invalid completion status')
                    if status == 'completed' and not interrupted:
                        session = NativeSession(self.name, project, thread)
                        self._issued.add(session)
                        yield event('completed', native_session=session, uncertain=False)
                    else:
                        yield event('cancelled' if status == 'interrupted' else 'failed', uncertain=True)
                    return
                if method == 'item/agentMessage/delta':
                    delta = params.get('delta')
                    if not isinstance(delta, str):
                        raise ProtocolError('Invalid delta')
                    yield event('text', text=delta)
                elif method in ('item/started', 'item/completed', 'turn/plan/updated', 'turn/diff/updated'):
                    # Treat payload as untrusted display-only data. No tool execution.
                    yield event('progress', method=method, payload=params)
        except (ProtocolError, OSError, EOFError, TypeError, AttributeError, RecursionError) as exc:
            # Never surface server error bodies/credentials as diagnostics.
            yield event('failed' if started else 'blocked', reason=type(exc).__name__, uncertain=started)
        finally:
            try:
                transport.close()
            finally:
                self._lock.release()

    @staticmethod
    def _id(value):
        if not isinstance(value, str) or not value or len(value) > 256 or not all(c.isalnum() or c in '-_' for c in value):
            raise ProtocolError('Invalid native ID')
        return value
