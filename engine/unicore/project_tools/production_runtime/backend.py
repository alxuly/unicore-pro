"""Experimental offline native check. No login, real model, or project apply.

Only the owning UI may call decide(); events/data are display values, not authority.
The configured Mac stand is deliberately fixed. This is NOT a live executor.
"""
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parent
from unicore.project_tools.container_transport import ContainerTransport, spec, env, strict
from unicore.project_tools.project_tools_session import ProjectToolsSession
from unicore.project_tools.runtime_spec import RuntimeSpec
from unicore.project_tools.sdk_channel import ProjectToolsChannel
from .synthetic_runtime import SyntheticRuntime as ControllerFixture

ORIGINAL = b'print("old")\n'
WRITTEN = b'print("written")\n'


def status(runtime=None):
    if runtime is not None and type(runtime)is not RuntimeSpec:raise ValueError('typed runtime required')
    return dict(experimental=True,live_enabled=False,auth_method_verified=False,subscription_entitlement_verified=False,
      auth='not_checked',auth_policy='synthetic_non_subscription',scope='synthetic_combined_check',
      permission_mode={'requested':'default','observed':None},project_apply=False,
      availability='configured_unverified' if (sys.platform in ('darwin','linux') if runtime is not None else sys.platform=='darwin') and Path(runtime.node if runtime else '/usr/local/bin/node').is_file() and (ROOT.parent.parent/'native_runtime/node_modules/@anthropic-ai/claude-agent-sdk/package.json').is_file() else 'unavailable',
      readiness={'ready':False,'reasons':['public_connector_unverified','immutable_settings_unverified','helper_policy_unverified','official_login_unverified','subscription_unverified','integration_unverified']})

class RuntimePreparation:
    def __init__(self,private_parent,*,runtime=None):
        if runtime is not None and type(runtime)is not RuntimeSpec:raise ValueError('typed runtime required')
        self.parent=Path(private_parent);self.runtime=runtime
    def status(self):
        value=status(self.runtime);value.update(state='blocked',scope='production_preparation',auth_policy='first_party_only');return value


class CombinedOfflineSession:
    def __init__(self, private_parent,*,runtime=None):
        if runtime is not None and type(runtime)is not RuntimeSpec:raise ValueError('typed runtime required')
        self.runtime=runtime
        self.parent = Path(private_parent)
        self._observed_mode = None
        self._events = queue.Queue(maxsize=64)
        self._cancel = threading.Event()
        self._lock = threading.RLock()
        self._mode_condition=threading.Condition(self._lock)
        self._thread = None
        self._session = None
        self._pending = set()
        self._started = False
        self._cleanup = False
        self._finished = False
        self.run_path = None
        self._copy_enabled = False
        self._copy_request = None
        self._successful = False

    def status(self):
        return status(self.runtime)

    def _emit(self, kind, data):
        # All producer data is bounded by the strict transport/broker contracts.
        detached = json.loads(json.dumps(data, ensure_ascii=True, allow_nan=False))
        try:
            self._events.put_nowait(dict(kind=kind, data=detached))
        except queue.Full:
            self.cancel()
            raise RuntimeError('UI event queue not consumed')

    def _announce_mode(self,item):
        if item!={'type':'permission_mode','requested':'default','observed':'default'}:raise ValueError('Manual mode not verified')
        with self._mode_condition:
            if self._observed_mode is not None or self._cancel.is_set():raise ValueError('duplicate/late mode')
            self._observed_mode='default'
            self._emit('permission_mode',{'requested':'default','observed':'default'})
            self._mode_condition.notify_all()
    def _await_mode(self,timeout=2):
        with self._mode_condition:
            deadline=time.monotonic()+timeout
            while self._observed_mode is None and not self._cancel.is_set() and time.monotonic()<deadline:
                self._mode_condition.wait(min(.1,max(0,deadline-time.monotonic())))
            return self._observed_mode=='default' and not self._cancel.is_set()

    def next_event(self, timeout=.1):
        return self._events.get(timeout=timeout)

    def start(self):
        with self._lock:
            if self._started or self._cancel.is_set():
                raise RuntimeError('offline check is single use')
            if self.status()['availability']=='unavailable':
                raise RuntimeError('pinned offline runtime unavailable; no fallback')
            self._started = True
            self._thread = threading.Thread(target=self._run, name='unicore-offline-check')
            self._thread.start()

    def enable_working_copy(self):
        """Host opt-in only; this grants no publication permission."""
        with self._lock:
            if self._started or self._cancel.is_set():
                raise RuntimeError('working copy must be requested before start')
            self._copy_enabled = True

    def working_copy_request(self):
        # No model event, quarantine locator or serialized review can mint this.
        with self._lock:
            if not self._successful or not self._cleanup or not self._finished or not self.join(0):
                raise RuntimeError('working copy unavailable before verified completion')
            if self._copy_request is None:
                raise RuntimeError('working copy was not explicitly requested')
            return self._copy_request

    def decide(self, request_id, allow):
        if type(request_id) is not str or type(allow) is not bool:
            return False
        with self._lock:
            if self._observed_mode!='default' or self._cancel.is_set() or request_id not in self._pending or self._session is None:
                return False
            self._pending.remove(request_id)
            return self._session.approve(request_id, allow)

    def cancel(self):
        self._cancel.set()
        with self._lock:
            self._pending.clear()
            self._mode_condition.notify_all()
            if self._session is not None:
                self._session.cancel.set()

    def running(self):
        """Worker liveness only, never a cleanup guarantee."""
        with self._lock:
            thread = self._thread
            return thread is not None and thread.is_alive()

    def join(self, timeout=None):
        thread = self._thread
        if thread is None:
            return True
        try:
            thread.join(timeout)
        except RuntimeError:
            # A start attempt that raised is not proof the worker never ran.
            return False
        return not thread.is_alive()

    def close(self):
        self.cancel()
        with self._lock:
            if not self._started and self._thread is None:
                return True
        return self.join(20) and self._cleanup

    @staticmethod
    def _close_session(session):
        result = session.close()
        return type(result) is dict and result.get('cleanup_confirmed') is True

    def _run(self):
        native = transport = session = bridge = proc = child = None
        serving = threading.Event()
        bridge_thread = stdout_thread = stderr_thread = None
        errors = []
        cleanup_errors = []
        review = None
        complete = None
        failed = None
        worker_cleanup = native_cleanup = False
        try:
            self._emit('phase', dict(phase='starting', **self.status()))
            # Reuse descriptor-only private-directory validation before publication.
            from unicore.project_tools import portable_project_staging as staging
            fd = staging._absolute_dir(self.parent)
            try:
                st = os.fstat(fd)
                if st.st_uid != os.getuid() or st.st_mode & 0o077:
                    raise ValueError('output parent must be owned and private')
                name = 'offline-check-' + str(uuid.uuid4())
                os.mkdir(name, mode=0o700, dir_fd=fd)
            finally:
                os.close(fd)
            self.run_path = self.parent / name
            source = self.run_path / 'synthetic-source'
            out = self.run_path / 'review'
            source.mkdir(mode=0o700)
            out.mkdir(mode=0o700)
            (source / 'main.py').write_bytes(ORIGINAL)
            native = ControllerFixture(self.run_path / 'native-state',runtime=self.runtime)
            transport = ContainerTransport(spec(self.run_path / 'worker-state',runtime=self.runtime))
            if self._cancel.is_set():
                raise RuntimeError('cancelled')
            name = native.start()
            if self._cancel.is_set():
                raise RuntimeError('cancelled')
            session = ProjectToolsSession(source.resolve(), ['main.py'], out.resolve(), transport, approval_timeout=30)
            native.verify_worker(transport)
            with self._lock:
                self._session = session
                if self._cancel.is_set():
                    session.cancel.set()
            parent, child = socket.socketpair()
            session_id = str(uuid.uuid4())
            bridge = ProjectToolsChannel(session, parent, session_id)
            def serve():
                try:
                    while not serving.is_set():
                        bridge.serve_once(.05)
                except Exception as error:
                    errors.append(type(error).__name__)
            bridge_thread = threading.Thread(target=serve)
            bridge_thread.start()
            argv=[self.runtime.node if self.runtime else '/usr/local/bin/node',str(ROOT/'run_sdk.mjs'),name,'allow',str(child.fileno()),session_id]
            metadata_fd=None
            try:
                fds=(child.fileno(),)
                if self.runtime is not None:
                    self.runtime.validate_for_execution()
                    raw=self.runtime.to_handoff_bytes()
                    metadata_fd,writer=os.pipe()
                    try:
                        os.set_blocking(metadata_fd,False);os.set_blocking(writer,False)
                        if os.write(writer,raw)!=len(raw):raise RuntimeError('runtime metadata incomplete')
                    finally:os.close(writer)
                    argv.append(str(metadata_fd));fds+=(metadata_fd,)
                proc=subprocess.Popen(argv,env=env(native.spec),pass_fds=fds,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            finally:
                if metadata_fd is not None:os.close(metadata_fd)
            child.close()
            child = None
            messages = queue.Queue(maxsize=1)
            def read_stdout():
                try:
                    while True:
                        raw=proc.stdout.readline(65537)
                        if len(raw)>65536 or not raw.endswith(b'\n'):raise ValueError('driver frame')
                        item=strict(raw)
                        if item.get('type')=='permission_mode':
                            self._announce_mode(item)
                        else:messages.put(item);break
                except Exception as error:
                    messages.put(dict(driver_error=type(error).__name__))
            def read_stderr():
                data = proc.stderr.read(8193)
                if len(data)>8192:
                    errors.append('driver stderr limit')
                    self.cancel()
            stdout_thread = threading.Thread(target=read_stdout)
            stderr_thread = threading.Thread(target=read_stderr)
            stdout_thread.start()
            stderr_thread.start()
            self._emit('phase', dict(phase='running', synthetic=True))
            deadline = time.monotonic()+120
            approvals = 0
            while time.monotonic()<deadline:
                if self._cancel.is_set():
                    raise RuntimeError('cancelled')
                if errors or native.errors:
                    raise RuntimeError('private channel or relay failed')
                try:
                    complete = messages.get_nowait()
                    break
                except queue.Empty:
                    pass
                try:
                    event = session.next_event(timeout=.05)
                except queue.Empty:
                    continue
                if event.kind == 'approval_required':
                    if not self._await_mode():raise RuntimeError('Manual mode unverified or cancelled')
                    with self._lock:
                        if self._cancel.is_set():raise RuntimeError('cancelled')
                        self._pending.add(event.data['request_id'])
                    approvals += 1
                    self._emit(event.kind, event.data)
            if complete is None:
                raise RuntimeError('offline check deadline')
            serving.set()
            bridge_thread.join(2)
            if bridge_thread.is_alive() or errors:
                raise RuntimeError('private channel did not finish cleanly')
            if (complete.get('type')!='driver_complete' or complete.get('error') or
                complete.get('pending') is not False or complete.get('tool_results')!=3 or
                complete.get('tool_errors')!=[False,False,False] or approvals!=3 or
                transport.count!=3 or session.data.get('main.py')!=WRITTEN or
                complete.get('native_canary_seen') is not False or
                not complete.get('results') or complete['results'][-1].get('subtype')!='success'):
                raise RuntimeError('offline scenario denied or incomplete')
            bridge.finish()
            review = session.review()
            if (source/'main.py').read_bytes()!=ORIGINAL or review.get('applied') is not False:
                raise RuntimeError('synthetic review invariant')
            if self._copy_enabled:
                from unicore.project_tools.reviewed_working_copy import WorkingCopyRequest
                with session.serial:
                    session._ensure()
                    self._copy_request = WorkingCopyRequest(
                        session.source_root, session.snapshot, dict(session.data), self.parent)
            proc.stdin.write(b'shutdown\n')
            proc.stdin.flush()
            proc.wait(timeout=5)
            if proc.returncode != 0:
                raise RuntimeError('driver failed')
        except Exception as error:
            failed = type(error).__name__
        finally:
            serving.set()
            with self._lock:
                self._pending.clear()
            if child is not None:
                child.close()
            for action in ([bridge.close] if bridge else []):
                try: action()
                except Exception: cleanup_errors.append('bridge cleanup')
            if bridge_thread:
                bridge_thread.join(2)
                if bridge_thread.is_alive(): cleanup_errors.append('bridge thread cleanup')
            if proc:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        try: proc.wait(timeout=3)
                        except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=3)
                except Exception: cleanup_errors.append('driver cleanup')
            for thread in (stdout_thread, stderr_thread):
                if thread:
                    thread.join(2)
                    if thread.is_alive(): cleanup_errors.append('driver pipe cleanup')
            if proc:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream:
                        try: stream.close()
                        except Exception: cleanup_errors.append('stream cleanup')
            if session:
                try:
                    if not self._close_session(session): cleanup_errors.append('session cleanup unconfirmed')
                except Exception: cleanup_errors.append('session cleanup')
            try: worker_cleanup = transport.close() if transport else True
            except Exception: cleanup_errors.append('worker cleanup')
            try: native_cleanup = native.close() if native else True
            except Exception: cleanup_errors.append('controller cleanup')
            if native is not None and native.errors and not self._cancel.is_set():failed=failed or 'RelayFailure'
            self._cleanup = worker_cleanup and native_cleanup and not cleanup_errors
            self._finished = True
            payload = dict(cleanup_diagnostic=native.cleanup_report() if native else {'stage':'not_started','error_type':None},boundary_evidence=native.boundary if native else {},scope='synthetic_combined_check',auth_policy='synthetic_non_subscription',permission_mode={'requested':'default','observed':self._observed_mode},auth_method_verified=False,worker_cleanup=worker_cleanup, controller_cleanup=native_cleanup,
                           cleanup_verified=self._cleanup, synthetic=True, live_enabled=False,
                           retained_path=str(self.run_path) if self.run_path else None)
            if failed or self._cancel.is_set() or not self._cleanup:
                payload.update(error=failed or 'cancelled or cleanup uncertain', cancelled=self._cancel.is_set())
                self._emit('cancelled' if self._cancel.is_set() else 'failed', payload)
            else:
                if self._copy_request is not None:
                    self._copy_request.producer_closed(True)
                self._successful = True
                payload['review'] = review
                self._emit('completed', payload)
