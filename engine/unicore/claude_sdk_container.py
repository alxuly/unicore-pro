"""Native subscription container transport integration. No live task gate bypass.

This inherits Office's existing task/event/approval interface, but only exposes
no-prompt diagnostics until native login, live permissions and network have been
accepted. Diagnostic success is deliberately never a task-completed event.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import threading
import time
import uuid
import sys
from .claude_container_lifecycle import AttemptStore, reconcile, recover_all

from .claude_executor import ClaudeExecutor
from .executors import ExecutionEvent


class ContainerTransportError(ValueError):
    pass


@dataclass(frozen=True)
class NativeContainerSpec:
    image: str
    socket: str
    config_volume: str
    docker_config: str
    state_dir: str
    docker: str = '/usr/local/bin/docker'
    node: str = '/usr/local/bin/node'

    def validate(self):
        if not isinstance(self.image, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', self.image):
            raise ContainerTransportError('A pinned local image ID is required')
        if not isinstance(self.config_volume, str) or not re.fullmatch(r'unicore-claude-[a-z0-9-]{1,64}', self.config_volume):
            raise ContainerTransportError('Dedicated native login volume required')
        if not isinstance(self.socket, str) or not self.socket.startswith('unix:///') or any(c in self.socket for c in '\r\n\0'):
            raise ContainerTransportError('Only an explicitly selected local Unix daemon is supported')
        for value in (self.docker, self.node, self.docker_config, self.state_dir):
            if not isinstance(value, str) or not Path(value).is_absolute() or any(c in value for c in '\r\n\0'):
                raise ContainerTransportError('Explicit absolute runtime paths required')


class ContainerClaudeExecutor(ClaudeExecutor):
    """Office-compatible adapter with no-prompt isolated transport diagnostics.

    `run` is fail-closed: even a native subscription login is insufficient until
    live approval/network/resume/import acceptance is complete. There is no
    operator boolean, environment variable or constructor switch to bypass it.
    """
    name = 'claude-code-container'

    def __init__(self, spec):
        super().__init__()
        spec.validate()
        self.spec = spec

    def _client_env(self):
        # Neither the Node helper nor the Docker client receives model/provider
        # credentials, endpoint overrides, Docker contexts or auth helpers.
        env = {k: os.environ[k] for k in ('HOME', 'PATH', 'TMPDIR', 'LANG', 'LC_ALL') if k in os.environ}
        env['DOCKER_CONFIG'] = self.spec.docker_config
        return env

    def startup_recovery(self):
        return recover_all(self.spec.__dict__)

    def _remove_owned(self, name):
        return reconcile(self.spec.__dict__, name)

    def _diagnostic(self, mode, cancel, timeout):
        if mode not in ('auth', 'handshake') or not 0 < timeout <= 30:
            raise ContainerTransportError('Invalid diagnostic mode or timeout')
        if cancel.is_set():
            return {'status': 'cancelled', 'started': False, 'cleanup_confirmed': True}
        name = 'unicore-sdk-' + str(uuid.uuid4())
        lease = None
        try:
            store = AttemptStore(self.spec.state_dir)
            lease = store.owner(name)
            lease.__enter__()
            store.begin(name, self.spec.socket, self.spec.image, self.spec.config_volume)
        except (OSError, ValueError):
            if lease is not None and getattr(lease,'fd',None) is not None:
                try: lease.__exit__(None,None,None)
                except OSError: pass
            return {'status': 'error', 'result': None, 'cleanup_confirmed': True,
                    'started': False, 'attempt_container': None}
        payload = dict(self.spec.__dict__, mode=mode, container_name=name,
                       python=sys.executable,
                       lifecycle=str(Path(__file__).with_name('claude_container_lifecycle.py')))
        helper = Path(__file__).with_name('claude_sdk_transport.mjs')
        proc = None
        selector = selectors.DefaultSelector()
        output = bytearray()
        status = 'error'
        data = None
        try:
            proc = subprocess.Popen([self.spec.node, str(helper)], env=self._client_env(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                start_new_session=True)
            # This frame contains runtime selection only. Task prompt/project
            # and account data are not part of the no-prompt protocol.
            proc.stdin.write(json.dumps(payload, allow_nan=False).encode() + b'\n')
            proc.stdin.flush()
            proc.stdin.close()
            os.set_blocking(proc.stdout.fileno(), False)
            selector.register(proc.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + timeout
            while selector.get_map():
                if cancel.is_set():
                    status = 'cancelled'
                    break
                if time.monotonic() >= deadline:
                    status = 'timeout'
                    break
                for key, _ in selector.select(.05):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    if len(output) > 65536:
                        raise ContainerTransportError('Diagnostic output limit exceeded')
            if not selector.get_map():
                proc.wait(timeout=3)
                data = json.loads(output)
                if proc.returncode != 0 or not isinstance(data, dict):
                    raise ContainerTransportError('Native diagnostic failed')
                # The helper is packaged trusted code, not model output. Still
                # reject unrelated/surprise fields and misleading success states.
                expected = {'status', 'mode', 'auth', 'initialized', 'user_prompts_sent'}
                if set(data) - expected or data.get('mode') != mode or (type(data.get('user_prompts_sent')) is not int or data['user_prompts_sent'] != 0):
                    raise ContainerTransportError('Invalid diagnostic response')
                if data.get('status') != 'ok':
                    raise ContainerTransportError('Native diagnostic unavailable')
                if mode == 'auth':
                    auth = data.get('auth')
                    if (not isinstance(auth, dict) or set(auth) != {'loggedIn', 'authMethod'}
                            or type(auth['loggedIn']) is not bool or not isinstance(auth['authMethod'], str)):
                        raise ContainerTransportError('Invalid authentication result')
                elif data.get('initialized') is not True:
                    raise ContainerTransportError('Native control initialization not confirmed')
                status = 'ok'
        except (OSError, ValueError, subprocess.SubprocessError):
            status = 'error'
        finally:
            selector.close()
            reaped = proc is None
            try:
                if proc is not None:
                    # Reaping failure must not bypass scoped container cleanup.
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(timeout=3)
                        reaped = True
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait(timeout=3)
                        reaped = True
            except (OSError, subprocess.SubprocessError):
                reaped = False
            finally:
                if proc is not None and proc.stdout:
                    proc.stdout.close()
                lease.__exit__(None,None,None)
                removed = self._remove_owned(name)
            # Durable create state distinguishes never-issued and known-CID
            # outcomes from ambiguous daemon creation; no success-only shortcut.
            cleaned = reaped and removed
        return {'status': status, 'result': data if status == 'ok' else None,
                'cleanup_confirmed': cleaned, 'started': proc is not None,
                'attempt_container': name if not cleaned else None}

    def diagnose(self, mode='auth', cancel=None, timeout=30):
        """No prompts, tools, model requests, token reads, or login initiation."""
        cancel = cancel or threading.Event()
        if not self._run_lock.acquire(blocking=False):
            return {'status': 'busy', 'cleanup_confirmed': False}
        try:
            return self._diagnostic(mode, cancel, timeout)
        finally:
            self._run_lock.release()

    def _run(self, task, cancel):
        def blocked(reason):
            return ExecutionEvent(task.task_id, 'blocked', {'reason': reason})
        try:
            project = Path(task.project).resolve(strict=True)
            if (not project.is_dir() or str(project) != task.trusted_project or
                    not task.task_id or not task.prompt or not 0 < task.timeout <= 3600):
                raise ValueError()
        except (OSError, ValueError, TypeError):
            yield blocked('Explicit trusted project and valid task required')
            return
        if cancel.is_set():
            yield ExecutionEvent(task.task_id, 'cancelled', {'uncertain': False})
            return
        # Deliberately do not stage or transmit project data during preflight.
        result = self._diagnostic('auth', cancel, min(task.timeout, 30))
        if result['status'] == 'cancelled':
            yield ExecutionEvent(task.task_id, 'cancelled', {'uncertain': not result['cleanup_confirmed'],
                'attempt_container': result.get('attempt_container')})
            return
        if result['status'] != 'ok' or not result['cleanup_confirmed']:
            yield ExecutionEvent(task.task_id, 'blocked', {
                'reason': 'Isolated native authentication check or cleanup could not be verified',
                'uncertain': not result['cleanup_confirmed'], 'attempt_container': result.get('attempt_container')})
            return
        auth = result['result'].get('auth', {})
        if auth.get('loggedIn') is not True or auth.get('authMethod') != 'claude.ai':
            yield blocked('Native Claude subscription login is required inside the isolated environment; no API fallback')
            return
        yield blocked('Live container execution is not enabled: network, native approvals, recovery and result-import acceptance remain unverified')
