"""Native Claude Code subscription adapter, conservative tool-less first slice.

Never overrides auth, endpoint or model. No shell, no permission bypass, no
configuration writes. Caller must explicitly trust the resolved project.
Not a sandbox: native Claude still reads context and may send it to Anthropic.
"""
import json
import errno
import queue
import sys
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import time
import threading
import uuid

from .executors import ExecutionEvent, NativeSession
from .claude_permissions import PermissionBroker


class PreflightError(ValueError):
    pass


class ClaudeExecutor:
    name = 'claude-code'
    MAX_LINE = 1024 * 1024
    MAX_OUTPUT = 16 * 1024 * 1024

    def __init__(self, executable='claude', env=None, coding=False):
        self.coding = coding
        self._broker = None
        self._run_lock = threading.Lock()
        self._cancel = None
        self._issued_sessions = set()
        self.executable = executable
        self.env = dict(os.environ if env is None else env)

    def approve(self, request_id, allow):
        """Host-only explicit decision; never call this based on model output."""
        return (self._broker is not None and self._cancel is not None and
                not self._cancel.is_set() and self._broker.approve(request_id, allow))

    @staticmethod
    def _observe_owned_exit(proc, timeout=0):
        """Observe our exact child without releasing its PID/group identity."""
        if proc.returncode is not None:
            raise ChildProcessError('Owned leader was already reaped')
        required = ('waitid', 'WNOWAIT', 'WEXITED', 'WNOHANG', 'P_PID',
                    'CLD_EXITED', 'CLD_KILLED', 'CLD_DUMPED')
        if not all(hasattr(os, name) for name in required):
            raise OSError('Non-reaping child observation unavailable')
        deadline = time.monotonic() + timeout
        while True:
            status = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            if status is not None:
                if status.si_pid != proc.pid or status.si_code not in (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED):
                    raise ChildProcessError('Invalid owned child exit observation')
                return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status
            if time.monotonic() >= deadline:
                return None
            time.sleep(.01)

    @staticmethod
    def _signal_owned_group(proc, sig):
        # Only this adapter reaps its Popen child. Never poll/reap and retry a
        # numeric group: the identifier could then belong to somebody else.
        if proc.returncode is not None:
            raise ChildProcessError('Owned leader was already reaped')
        os.killpg(proc.pid, sig)

    @classmethod
    def _cleanup_owned(cls, proc):
        """Bounded cleanup; None means verified absence, not a sandbox guarantee."""
        if proc.returncode is not None:
            return 'leader_already_reaped'
        problem = None
        ownership_observed = False
        try:
            exited = cls._observe_owned_exit(proc)
            ownership_observed = True
            signals = (signal.SIGKILL,) if exited is not None else (signal.SIGTERM, signal.SIGKILL)
            for sig in signals:
                try:
                    cls._signal_owned_group(proc, sig)
                except ProcessLookupError:
                    pass
                except PermissionError as error:
                    # EPERM is not absence. Only Darwin's exact exited-leader
                    # case can defer this error until a post-reap ESRCH probe.
                    if error.errno != errno.EPERM or sys.platform != 'darwin' or exited is None:
                        raise
                if sig == signal.SIGTERM:
                    ownership_observed = False
                    exited = cls._observe_owned_exit(proc, 1)
                    ownership_observed = True
        except (OSError, ValueError) as error:
            problem = 'group_cleanup_unverified:' + type(error).__name__
            # An owned, still-unreaped child may be killed directly. This does
            # NOT establish descendant cleanup or upgrade the outcome to success.
            if ownership_observed and proc.returncode is None:
                try:
                    os.kill(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        try:
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return problem or 'owned_child_not_reaped'
        try:
            os.killpg(proc.pid, 0)  # Nonmutating only after reap. Never retry TERM/KILL.
        except ProcessLookupError:
            return problem
        except OSError:
            return problem or 'group_absence_unverified'
        return problem or 'group_still_present'

    def _preflight(self, task):
        raise PreflightError('Native Claude execution is disabled: effective managed configuration and hook isolation cannot yet be verified')

    def _experimental_preflight(self, task):
        # Dormant implementation for offline fixtures only. No production caller.
        if self.coding:
            raise PreflightError('Coding is disabled: effective managed permission policy cannot yet be verified')
        if os.name != 'posix':
            raise PreflightError('POSIX process-group cancellation required')
        if not all(hasattr(os, name) for name in ('waitid', 'WNOWAIT', 'WEXITED', 'WNOHANG', 'P_PID')):
            raise PreflightError('Non-reaping process ownership observation required')
        project = Path(task.project).resolve(strict=True)
        if not project.is_dir() or str(project) != task.trusted_project:
            raise PreflightError('Explicit trust of this resolved project is required')
        if not task.task_id or not task.prompt or not (0 < task.timeout <= 3600):
            raise PreflightError('Invalid task or timeout')
        if task.resume:
            if task.resume not in self._issued_sessions:
                raise PreflightError('Resume requires a session issued and completed by this executor; durable provenance not integrated')
            if (task.resume.executor != self.name or task.resume.project != str(project)):
                raise PreflightError('Resume backend/project mismatch')
            try:
                uuid.UUID(task.resume.session_id)
            except (ValueError, TypeError, AttributeError):
                raise PreflightError('Invalid native session ID') from None
        # credential homes. Native CLI owns normal login/keychain access via HOME.
        forbidden = [k for k in self.env if k.startswith(('ANTHROPIC_', 'CLAUDE_', 'CLAUDECODE'))]
        if forbidden:
            raise PreflightError('Claude/Anthropic environment overrides must be removed explicitly')
        # Reject discovered project execution configuration before even --version.
        for base in (project, *project.parents):
            for rel in ('.mcp.json', '.claude/settings.json', '.claude/settings.local.json',
                        '.claude/plugins', '.claude/agents', '.claude/skills'):
                if (base / rel).exists() or (base / rel).is_symlink():
                    raise PreflightError('Project hooks/MCP/extensions require separate review: ' + str(base / rel))
        for base in (Path('/etc/claude-code'), Path('/Library/Application Support/ClaudeCode')):
            if base.exists():
                raise PreflightError('Managed Claude policy requires separate review')
        env = {k: v for k, v in self.env.items()
               if k in ('HOME', 'PATH', 'LANG', 'LC_ALL', 'TMPDIR', 'USER', 'LOGNAME', 'SHELL')}
        # Background children are not supported by this contract.
        env['CLAUDE_CODE_DISABLE_BACKGROUND_TASKS'] = '1'
        try:
            version = subprocess.run([self.executable, '--version'], cwd=project,
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=5, check=True).stdout.decode('utf-8')
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise PreflightError('Cannot verify installed Claude Code version') from None
        match = re.fullmatch(r'(2\.1\.(\d+)) \(Claude Code\)\s*', version)
        if not match or int(match[2]) < 259:
            raise PreflightError('Requires verified Claude Code 2.1.259+ in 2.1 series')
        return project, env

    def run(self, task, cancel):
        if not self._run_lock.acquire(blocking=False):
            yield ExecutionEvent(task.task_id, 'blocked', {'reason': 'Executor is already running'})
            return
        try:
            self._cancel = cancel
            yield from self._run(task, cancel)
        finally:
            self._cancel = None
            self._run_lock.release()

    def _run(self, task, cancel):
        def event(kind, **data):
            return ExecutionEvent(task.task_id, kind, data)
        try:
            project, env = self._preflight(task)
        except (PreflightError, OSError) as exc:
            yield event('blocked', reason=str(exc))
            return
        if cancel.is_set():
            yield event('cancelled', uncertain=False)
            return
        command = [self.executable, '-p', '--output-format', 'stream-json', '--verbose',
            '--restricted', '--tools', '', '--disallowedTools', '*',
            '--permission-mode', 'default', '--permission-prompts', 'none',
            '--setting-sources', '', '--settings', '{"disableAllHooks":true}',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--no-chrome']
        if self.coding:
            if self._broker is not None:
                yield event('blocked', reason='Executor is already running')
                return
            try:
                self._broker = PermissionBroker(timeout=min(60, task.timeout))
            except OSError:
                yield event('blocked', reason='Local approval channel unavailable')
                return
            command[command.index('--tools') + 1] = 'Read,Glob,Grep,Edit,Write,Bash'
            # Remove global deny only for explicit coding mode. Other tools remain
            # unavailable; ask rules force mutations/commands through the broker.
            i = command.index('--disallowedTools')
            del command[i:i+2]
            command[command.index('--permission-prompts') + 1] = 'host'
            command[command.index('--settings') + 1] = json.dumps({
                'disableAllHooks': True, 'sandbox': {'autoAllowBashIfSandboxed': False}, 'permissions': {
                    'ask': ['Bash', 'Edit', 'Write'],
                    'deny': ['Agent', 'WebFetch', 'WebSearch']}})
            command[command.index('--mcp-config') + 1] = json.dumps({'mcpServers': {
                'unicore_permissions': {'command': sys.executable,
                    'args': [str(Path(__file__).with_name('claude_permissions.py')), self._broker.path]}}})
            command += ['--permission-prompt-tool', 'mcp__unicore_permissions__approve']
        if task.resume:
            command += ['--resume', task.resume.session_id]
        # Prompt via stdin, never argv (option injection/process-list leakage).
        try:
            proc = subprocess.Popen(command, cwd=project, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True)
        except OSError:
            if self._broker:
                self._broker.close()
                self._broker = None
            yield event('blocked', reason='Cannot start Claude Code')
            return
        selector = selectors.DefaultSelector()
        buffers = {proc.stdout: b'', proc.stderr: b''}
        for stream in buffers:
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ)
        payload = (task.prompt + '\n').encode()
        os.set_blocking(proc.stdin.fileno(), False)
        selector.register(proc.stdin, selectors.EVENT_WRITE)
        session = None
        result = None
        size = 0
        failure = None
        started = time.monotonic()
        terminal = None
        trailing_events = []
        try:
            yield event('started', executor=self.name)
            while selector.get_map():
                if self._broker:
                    while True:
                        try:
                            kind, data = self._broker.events.get_nowait()
                        except queue.Empty:
                            break
                        yield ExecutionEvent(task.task_id, kind, data)
                if cancel.is_set():
                    failure = 'cancelled'
                    break
                if time.monotonic() - started > task.timeout:
                    failure = 'timeout'
                    break
                for key, _ in selector.select(.05):
                    stream = key.fileobj
                    if stream is proc.stdin:
                        try:
                            payload = payload[os.write(stream.fileno(), payload):]
                        except BrokenPipeError:
                            payload = b''
                        if not payload:
                            selector.unregister(stream)
                            stream.close()
                        continue
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        selector.unregister(stream)
                        if stream is proc.stdout and buffers[stream].strip():
                            failure = 'truncated_output'
                        continue
                    size += len(chunk)
                    if size > self.MAX_OUTPUT:
                        failure = 'output_limit'
                        break
                    if stream is proc.stderr:
                        # Stderr may contain secrets/context. Never forward raw logs.
                        continue
                    buffers[stream] += chunk
                    while b'\n' in buffers[stream]:
                        line, buffers[stream] = buffers[stream].split(b'\n', 1)
                        if len(line) > self.MAX_LINE:
                            failure = 'output_limit'
                            break
                        try:
                            obj = json.loads(line)
                            if not isinstance(obj, dict):
                                raise ValueError()
                            typ = obj.get('type')
                            ident = obj.get('session_id')
                            if ident:
                                uuid.UUID(ident)
                                if session and ident != session.session_id:
                                    raise ValueError()
                                if task.resume and ident != task.resume.session_id:
                                    raise ValueError()
                                if session is None:
                                    session = NativeSession(self.name, str(project), ident)
                                    yield event('session', session=session)
                            if typ == 'result':
                                if result is not None:
                                    raise ValueError()
                                result = obj
                            elif typ == 'assistant':
                                for item in obj.get('message', {}).get('content', []):
                                    if item.get('type') == 'text':
                                        yield event('text', text=item['text'])
                                    elif item.get('type') == 'tool_use':
                                        if self.coding:
                                            yield event('tool_call', tool_name=item.get('name'), tool_use_id=item.get('id'))
                                        else:
                                            failure = 'permission_required'
                            elif typ in ('control_request', 'permission_request'):
                                failure = 'permission_required'
                            elif typ not in ('system', 'user', 'stream_event', 'rate_limit_event'):
                                failure = 'unsupported_event'
                        except (ValueError, TypeError, AttributeError, KeyError):
                            failure = 'malformed_output'
                        if failure:
                            break
                    if len(buffers[stream]) > self.MAX_LINE:
                        failure = 'output_limit'
                    if failure:
                        break
                if failure:
                    break
            if failure:
                terminal = event('awaiting_approval' if failure == 'permission_required' else
                            'cancelled' if failure == 'cancelled' else 'unknown',
                            reason=failure, uncertain=True)
            else:
                remaining = max(.01, task.timeout - (time.monotonic() - started))
                try:
                    code = self._observe_owned_exit(proc, remaining)
                except subprocess.TimeoutExpired:
                    code = None
                if result and result.get('permission_denials'):
                    terminal = event('awaiting_approval', reason='Native CLI denied permission', uncertain=True)
                elif (code == 0 and session and result and result.get('subtype') == 'success'
                      and result.get('is_error') is False):
                    terminal = event('completed', result=result.get('result', ''), session=session,
                                usage=result.get('usage', {}))
                elif result and result.get('is_error') is True:
                    terminal = event('failed', reason='Native CLI reported failure', uncertain=True)
                else:
                    terminal = event('unknown', reason='No verified successful terminal result', uncertain=True)
        except (OSError, UnicodeError, RecursionError):
            terminal = event('unknown', reason='Transport failure', uncertain=True)
        finally:
            if self._broker:
                self._broker.close()
                while True:
                    try:
                        kind, data = self._broker.events.get_nowait()
                    except queue.Empty:
                        break
                    if kind == 'approval_resolved':
                        trailing_events.append(ExecutionEvent(task.task_id, kind, data))
                self._broker = None
            cleanup_error = self._cleanup_owned(proc)
            if cleanup_error is not None:
                terminal = event('unknown', reason='cleanup_unverified',
                                 cleanup=cleanup_error, uncertain=True)
            selector.close()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if not stream.closed:
                    stream.close()
        if terminal is not None and terminal.kind == 'completed':
            self._issued_sessions.add(session)
        yield from trailing_events
        if terminal is not None:
            yield terminal
