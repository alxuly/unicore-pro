""
import json
import os
import select
import signal
import subprocess
import threading
import time

ALLOWED_TOOLS = frozenset(('office_status', 'ask_expert', 'office_open'))
MAX_MESSAGE = 1024 * 1024


class MCPError(RuntimeError):
    pass


class OfficeBridge:
    def __init__(self, config, project, cancel_event=None, *, managed_contract=None, source_binding=None):
        self.managed_contract=managed_contract
        self.source_binding=source_binding
        self.config = config
        self.project = str(project)
        self.cancel = cancel_event if cancel_event is not None else threading.Event()
        self.process = None
        self.sequence = 0
        self.buffer = b''
        self.lock = threading.RLock()
        self.secrets = []

    def _managed_check(self, *, require_office=False):
        if self.source_binding is not None:
            if require_office:self.source_binding.validate_office_current()
            else:self.source_binding.validate_current()
            if self.managed_contract is None or self.source_binding.office_contract!=self.managed_contract:
                raise MCPError('Office source binding differs from its claimed contract')
        if self.managed_contract is None:return
        contract=self.managed_contract.validate()
        if contract.session_id is None or self.project!=str(contract.layout.project):
            raise MCPError('Managed Office bridge requires its claimed scope')
        if contract.read_pinned(contract.office_path)['mcp']!=self.config:
            raise MCPError('Managed Office bridge configuration changed')

    def _environment(self):
        names = ('PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'TMP', 'TEMP', 'LANG', 'LC_ALL', 'LC_CTYPE')
        env = {name: os.environ[name] for name in names if name in os.environ}
        env.update(self.config['env'])
        for target, source in self.config['env_refs'].items():
            value = os.environ.get(source)
            if not value or '\0' in value or len(value) > 32768:
                raise MCPError('Office MCP credential reference is unavailable')
            env[target] = value
            self.secrets.append(value)
        if self.managed_contract is not None:
            from .managed_workspace import managed_child_environment
            env=managed_child_environment(self.managed_contract.layout,env)
        if self.source_binding is not None:
            env['UNICORE_CATALOG_GENERATION']=self.source_binding.catalog_generation
        env['PYTHONNOUSERSITE'] = '1'
        return env

    def __enter__(self):
        self._managed_check()
        if os.name != 'posix':
            raise MCPError('Office MCP process cleanup requires POSIX')
        if self.cancel.is_set():
            raise MCPError('Office MCP cancelled')
        try:
            self.process = subprocess.Popen(self.config['command'], cwd=self.project, env=self._environment(),
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            start_new_session=True, bufsize=0)
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
            reply = self.request('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {},
                                                'clientInfo': {'name': 'unicore-alpha', 'version': '0.1'}})
            if reply.get('protocolVersion') not in ('2024-11-05', '2025-03-26', '2025-06-18'):
                raise MCPError('Office MCP returned an unsupported protocol')
            self._write({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, time.monotonic() + self.config['timeout'])
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_):
        self.close()

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        for signum in (signal.SIGTERM, signal.SIGKILL):
            if process.poll() is not None:
                try:
                    # A new process reusing the reaped leader PID is not ours.
                    os.getpgid(process.pid)
                except ProcessLookupError:
                    pass
                else:
                    break
            try:
                os.killpg(process.pid, signum)
            except ProcessLookupError:
                pass
            except OSError:
                # Do not expose command/env/diagnostics in cleanup errors.
                pass
            try:
                process.wait(timeout=.15)
            except subprocess.TimeoutExpired:
                pass
        for pipe in (process.stdin, process.stdout):
            if pipe:
                pipe.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise MCPError('Office MCP process cleanup failed') from None

    def _check(self, deadline):
        if self.cancel.is_set():
            raise MCPError('Office MCP cancelled')
        if time.monotonic() >= deadline:
            raise MCPError('Office MCP timed out; do not automatically replay an uncertain tool call')
        if self.process is None:
            raise MCPError('Office MCP is closed')

    def _write(self, value, deadline):
        data = json.dumps(value, ensure_ascii=True, allow_nan=False).encode() + b'\n'
        if len(data) > MAX_MESSAGE:
            raise MCPError('Office MCP request exceeds size limit')
        while data:
            self._check(deadline)
            fd = self.process.stdin.fileno()
            if select.select([], [fd], [], .05)[1]:
                try:
                    size = os.write(fd, data)
                    data = data[size:]
                except BlockingIOError:
                    pass

    def _read(self, deadline):
        while True:
            self._check(deadline)
            if b'\n' in self.buffer:
                line, self.buffer = self.buffer.split(b'\n', 1)
                if len(line) > MAX_MESSAGE:
                    raise MCPError('Office MCP response exceeds size limit')
                try:
                    value = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    raise MCPError('Office MCP returned malformed JSON') from None
                if not isinstance(value, dict):
                    raise MCPError('Office MCP returned a non-object response')
                return value
            if len(self.buffer) > MAX_MESSAGE:
                raise MCPError('Office MCP response exceeds size limit')
            fd = self.process.stdout.fileno()
            if select.select([fd], [], [], .05)[0]:
                data = os.read(fd, 65536)
                if not data:
                    raise MCPError('Office MCP closed its output')
                self.buffer += data

    def request(self, method, params):
        self._managed_check(require_office=(method=='tools/call' and isinstance(params,dict) and params.get('name')=='ask_expert'))
        if method not in ('initialize', 'tools/list', 'tools/call'):
            raise MCPError('Office MCP method is not allowed')
        with self.lock:
            self.sequence += 1
            ident = self.sequence
            deadline = time.monotonic() + self.config['timeout']
            try:
                self._write({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params}, deadline)
                for _ in range(32):
                    response = self._read(deadline)
                    if response.get('jsonrpc') != '2.0':
                        raise MCPError('Office MCP returned an invalid protocol envelope')
                    if 'id' not in response:  # bounded notifications are ignored
                        continue
                    if response['id'] != ident:
                        raise MCPError('Office MCP response ID mismatch')
                    if 'error' in response:
                        raise MCPError('Office MCP request failed')
                    if not isinstance(response.get('result'), dict):
                        raise MCPError('Office MCP returned an invalid result')
                    return self._redact(response['result'])
                raise MCPError('Office MCP notification limit exceeded')
            except (MCPError, OSError, ValueError, TypeError, RecursionError):
                self.close()
                raise MCPError('Office MCP request failed, cancelled, or timed out; outcome may be uncertain') from None

    def _redact(self, value):
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, '[redacted]')
            return value
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        if isinstance(value, dict):
            return {self._redact(key): self._redact(item) for key, item in value.items()}
        return value

    def register(self, executor):
        definitions = self.request('tools/list', {}).get('tools')
        if not isinstance(definitions, list) or len(definitions) > 32:
            raise MCPError('Office MCP returned invalid tool definitions')
        seen = set()
        for tool in definitions:
            if not isinstance(tool, dict) or not isinstance(tool.get('name'), str) or tool.get('name') not in ALLOWED_TOOLS:
                continue
            name = tool['name']
            schema = tool.get('inputSchema')
            if name in seen or not isinstance(schema, dict) or schema.get('type') != 'object':
                raise MCPError('Office MCP returned invalid or duplicate tool schema')
            seen.add(name)
            description = str(tool.get('description', ''))[:4096]
            if self.managed_contract is not None and name=='office_open':
                description='Unavailable in managed Office: no resource-management window or process is opened.'
            description += (' Office helpers execute work only via delegate_tasks with an explicit helper model route. '
                            'Experts only advise via ask_expert; office_open asks the user to manage resources.')
            executor.add_tool({'type': 'function', 'function': {'name': name, 'description': description,
                                                               'parameters': schema}},
                              lambda arguments, tool_name=name: self.call(tool_name, arguments))
        if seen != ALLOWED_TOOLS:
            raise MCPError('Office MCP is missing required tools')

    def call(self, name, arguments):
        if self.managed_contract is not None and name=='office_open':
            return json.dumps({'ok':False,'error':{'code':'office_mcp_error','message':'Opening resource-management windows is unavailable in managed Office; use the existing HOST owner directly.'}})
        if name not in ALLOWED_TOOLS:
            return json.dumps({'ok': False, 'error': {'code': 'office_mcp_error', 'message': 'Tool not allowed'}})
        try:
            result = self.request('tools/call', {'name': name, 'arguments': arguments})
            return json.dumps({'ok': not bool(result.get('isError')), 'content': result.get('content', [])}, ensure_ascii=True)
        except MCPError:
            return json.dumps({'ok': False, 'error': {'code': 'office_mcp_error',
                               'message': 'Office tool failed, cancelled, or timed out; inspect state before retrying'}})
