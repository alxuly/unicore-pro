"""Background commands of the main agent: start_command, command_output, stop_command.

- start_command needs the same permission as run_command (--allow-command or the approval dialog); YOLO never
  covers it, plan mode refuses it. command_output only reads what a job printed; stop_command ends a job.
- Each job runs under a tiny supervisor process that holds a pipe from [unicore]. When [unicore] exits or crashes,
  the pipe closes and the supervisor ends the job's whole process group. A normal exit also stops every job.
- Journal: starting is an ordinary tool action; its result (the job id) is its known outcome. If [unicore] dies
  before that result is saved, the action stays unknown and is never replayed, and the job itself was ended by its
  supervisor. Job ids are random, so an id from an earlier run never names a new job.
- Caps: MAX_RUNNING jobs at a time, MAX_JOBS kept records, BUFFER bytes of unread output per job (older output is
  dropped and the drop is reported), MAX_READ bytes per command_output call.
"""
import os
import secrets
import signal
import subprocess
import sys
import threading
import time

from .tools import ToolError, _dumps, _schema

MAX_RUNNING = 4
MAX_JOBS = 16
BUFFER = 512 * 1024
MAX_READ = 16 * 1024

# Runs with `python -I -c`: nothing is imported from the project directory.
SUPERVISOR = r'''
import os, signal, subprocess, sys, threading, time
try:
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)
except OSError as exc:
    sys.stdout.write('[unicore] cannot start: %s\n' % exc)
    sys.stdout.flush()
    sys.exit(127)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGINT, signal.SIG_IGN)
def watch():
    try:
        while os.read(0, 4096):
            pass
    except OSError:
        pass
    # [unicore] is gone: end the whole group, the job first, then this supervisor.
    try:
        os.killpg(0, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and child.poll() is None:
        time.sleep(0.05)
    os.killpg(0, signal.SIGKILL)
threading.Thread(target=watch, daemon=True).start()
code = child.wait()
sys.exit(128 - code if code < 0 else code)
'''


def _complete(data):
    """Length of the longest prefix of data that does not end inside a UTF-8 sequence."""
    end = len(data)
    lead = end - 1
    while lead >= 0 and end - lead <= 4 and 0x80 <= data[lead] <= 0xbf:
        lead -= 1
    if lead < 0 or end - lead > 4:
        return end
    byte = data[lead]
    need = 2 if byte >> 5 == 0b110 else 3 if byte >> 4 == 0b1110 else 4 if byte >> 3 == 0b11110 else 1
    return end if end - lead >= need else lead


def _signal_group(pid, sig):
    if os.name != 'posix':
        return False            # Windows: _end_tree() (a Job object), there are no process groups to signal
    try:
        os.killpg(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _end_tree(process, hard=False):
    """Stop a job and everything it started. POSIX: the process group (SIGTERM, then SIGKILL). Windows: the Job
    object the job runs in (platform_compat.start_group) — the same tree cleanup run_command uses."""
    if os.name == 'posix':
        _signal_group(process.pid, signal.SIGKILL if hard else signal.SIGTERM)
        return
    from . import platform_compat
    try:
        platform_compat.stop_group_windows(process, timeout=3)
    except Exception:  # noqa: BLE001 - an exited tree
        pass


def _close_stdin(process):
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass


class Job:
    def __init__(self, job_id, argv, process, timeout):
        self.id, self.argv, self.process = job_id, list(argv), process
        self.started = time.monotonic()
        self.finished = None
        self.deadline = None if timeout is None else self.started + timeout
        self.buffer = bytearray()
        self.base = 0              # absolute offset of buffer[0]
        self.read_pos = 0          # absolute offset the model has read up to
        self.status = 'running'
        self.exit_code = None
        self.stop_reason = None
        self.changed = threading.Condition()
        self.reader = threading.Thread(target=self._read, name='unicore-job-read', daemon=True)
        self.waiter = threading.Thread(target=self._wait, name='unicore-job-wait', daemon=True)

    def feed(self, chunk):
        """Output of an adopted command (its readers belong to run_command, see JobManager.adopt)."""
        with self.changed:
            self.buffer += chunk
            if len(self.buffer) > BUFFER:
                drop = len(self.buffer) - BUFFER
                del self.buffer[:drop]
                self.base += drop
            self.changed.notify_all()

    def peek(self, lines=40):
        """The last lines for the person's view; the model's read position does not move."""
        with self.changed:
            data = bytes(self.buffer[-64 * 1024:])
        text = data.decode('utf-8', errors='replace').replace('\r\n', '\n')
        rows = [row.split('\r')[-1] for row in text.split('\n')]
        while rows and not rows[-1].strip():
            rows.pop()
        return rows[-lines:]

    def command(self, limit=60):
        text = ' '.join(self.argv)
        return text if len(text) <= limit else text[:limit - 1] + '…'

    def _read(self):
        stream = self.process.stdout
        try:
            while True:
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    break
                with self.changed:
                    self.buffer += chunk
                    if len(self.buffer) > BUFFER:
                        drop = len(self.buffer) - BUFFER
                        del self.buffer[:drop]
                        self.base += drop
                    self.changed.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _wait(self):
        while True:
            try:
                code = self.process.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if self.deadline is not None and time.monotonic() >= self.deadline and self.stop_reason is None:
                    self.stop('timed_out')
        # Like run_command: the job ends with its command; leftover processes of its group are stopped.
        if os.name != 'posix':
            _end_tree(self.process, hard=True)       # leftovers of the job's tree (its Job object)
        elif _signal_group(self.process.pid, signal.SIGTERM):
            time.sleep(0.3)
            _signal_group(self.process.pid, signal.SIGKILL)
        self.reader.join(timeout=5)
        _close_stdin(self.process)
        with self.changed:
            self.exit_code = code
            self.finished = time.monotonic()
            self.status = self.stop_reason or ('exited' if code == 0 else 'failed')
            self.changed.notify_all()

    def stop(self, reason='stopped'):
        with self.changed:
            if self.status != 'running':
                return
            self.stop_reason = self.stop_reason or reason
        _end_tree(self.process)
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        _end_tree(self.process, hard=True)

    def take(self):
        """New output since the last read (bounded), bytes dropped before it, bytes still unread. Lock held."""
        start = max(self.read_pos, self.base)
        dropped = start - self.read_pos
        data = bytes(self.buffer[start - self.base:start - self.base + MAX_READ])
        total = self.base + len(self.buffer)
        if not (self.status != 'running' and start + len(data) == total):
            data = data[:_complete(data)]            # never cut a UTF-8 character that may still be arriving
        self.read_pos = start + len(data)
        return data.decode('utf-8', errors='replace'), dropped, total - self.read_pos

    def view(self):
        return {'job_id': self.id, 'command': self.command(), 'status': self.status, 'exit_code': self.exit_code,
                'seconds': int((self.finished or time.monotonic()) - self.started)}


class JobManager:
    def __init__(self, executor):
        self.core = executor
        self.jobs = {}
        self.lock = threading.Lock()
        self.closed = False

    def running(self):
        with self.lock:
            return [job for job in self.jobs.values() if job.status == 'running']

    def _job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None:
            raise ToolError('unknown_job', 'No background job %s in this run. Jobs end when [unicore] exits or '
                            'crashes; check the actual state (processes, ports, files) before starting it again.' % job_id)
        return job

    def start(self, args):
        cwd = self.core._path(args.get('cwd', '.'))
        if not cwd.is_dir():
            raise ToolError('invalid_path', 'Command cwd must be a project directory')
        if not args['argv'][0]:
            raise ToolError('invalid_arguments', 'Executable must not be empty')
        with self.lock:
            if self.closed:
                raise ToolError('cancelled', 'Background jobs are shutting down')
            if sum(job.status == 'running' for job in self.jobs.values()) >= MAX_RUNNING:
                raise ToolError('job_limit', 'At most %d background jobs run at once; stop one with stop_command' % MAX_RUNNING)
            finished = [key for key, job in self.jobs.items() if job.status != 'running']
            while len(self.jobs) >= MAX_JOBS and finished:
                del self.jobs[finished.pop(0)]
            job_id = 'job-' + secrets.token_hex(3)
            if os.name == 'posix':
                process = subprocess.Popen([sys.executable, '-I', '-c', SUPERVISOR, *args['argv']], cwd=str(cwd),
                                           env=self.core._environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, shell=False, start_new_session=True)
            else:
                # Windows: a kill-on-close Job object plays the supervisor — when [unicore] exits or crashes, its
                # handle closes and Windows ends the whole tree (platform_compat.start_group).
                from . import platform_compat
                try:
                    process = platform_compat.start_group(list(args['argv']), cwd=str(cwd), env=self.core._environment(),
                                                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                          stderr=subprocess.STDOUT, shell=False)
                except OSError as exc:
                    raise ToolError('command_failed', 'Cannot start: %s' % exc) from None
            job = Job(job_id, args['argv'], process, args.get('timeout'))
            job.cwd = cwd
            self.jobs[job_id] = job
        job.reader.start()
        job.waiter.start()
        # A moment for an immediate failure (missing program, bad flag) to show up in the result.
        with job.changed:
            job.changed.wait_for(lambda: job.status != 'running', timeout=0.5)
            output, dropped, more = job.take()
            view = job.view()
        result = dict(ok=True, **view, output=output, more_output=more > 0,
                      note='Runs in the background until it exits, stop_command, or [unicore] exits. '
                           'Read new output with command_output.')
        if dropped:
            result['dropped_bytes'] = dropped
        return _dumps(result)

    def output(self, args):
        if 'job_id' not in args:
            with self.lock:
                jobs = [job.view() for job in self.jobs.values()]
            return _dumps({'ok': True, 'jobs': jobs})
        job = self._job(args['job_id'])
        wait = args.get('wait', 0)
        cancel = self.core.cancel_event
        deadline = time.monotonic() + wait
        with job.changed:
            while (wait and job.status == 'running' and job.base + len(job.buffer) <= job.read_pos
                   and time.monotonic() < deadline and not cancel.is_set()):
                job.changed.wait(timeout=min(0.2, max(0.0, deadline - time.monotonic())))
            output, dropped, more = job.take()
            result = dict(ok=True, **job.view(), output=output, more_output=more > 0)
        if dropped:
            result['dropped_bytes'] = dropped
        return _dumps(result)

    def stop(self, args):
        job = self._job(args['job_id'])
        job.stop()
        job.waiter.join(timeout=8)
        with job.changed:
            output, dropped, more = job.take()
            result = dict(ok=True, **job.view(), output=output, more_output=more > 0)
        if dropped:
            result['dropped_bytes'] = dropped
        return _dumps(result)

    def adopt(self, argv, process, readers, initial, timeout=None):
        """A foreground run_command the person moved to the background (a click on its step, 2.12). Its process
        keeps running; run_command's readers go on and feed this job; command_output/stop_command work as usual."""
        with self.lock:
            if self.closed:
                raise ToolError('cancelled', 'Background jobs are shutting down')
            if sum(job.status == 'running' for job in self.jobs.values()) >= MAX_RUNNING:
                raise ToolError('job_limit', 'At most %d background jobs run at once' % MAX_RUNNING)
            finished = [key for key, job in self.jobs.items() if job.status != 'running']
            while len(self.jobs) >= MAX_JOBS and finished:
                del self.jobs[finished.pop(0)]
            job = Job('job-' + secrets.token_hex(3), argv, process, timeout)
            job.adopted = True

            class _Readers:
                @staticmethod
                def join(timeout=None):
                    for reader in readers:
                        if reader.ident is not None:
                            reader.join(timeout=timeout)
            job.reader = _Readers()
            if initial:
                job.feed(bytes(initial))
                job.read_pos = job.base + len(job.buffer)      # the model already saw this part in the result
            self.jobs[job.id] = job
        job.waiter.start()
        return job

    def all(self):
        with self.lock:
            return list(self.jobs.values())

    def close(self):
        """Stop every job (called when [unicore] exits)."""
        with self.lock:
            self.closed = True
            jobs = [job for job in self.jobs.values() if job.status == 'running']
        for job in jobs:
            with job.changed:
                job.stop_reason = job.stop_reason or 'stopped'
            _end_tree(job.process)
        deadline = time.monotonic() + 2
        for job in jobs:
            try:
                job.process.wait(timeout=max(0.05, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            _end_tree(job.process, hard=True)
            _close_stdin(job.process)
        for job in jobs:
            job.waiter.join(timeout=3)

    def status_text(self):
        """Short footer text for running jobs, '' when none."""
        running = self.running()
        if not running:
            return ''
        return 'Фон: ' + running[0].command(40) + (' (+' + str(len(running) - 1) + ')' if len(running) > 1 else '')


def register(executor):
    """Add the background command tools to a ToolExecutor; returns the manager (close() it on exit)."""
    manager = JobManager(executor)
    executor.background = manager          # run_command hands a command over here (a click on its step)
    path = {'type': 'string', 'minLength': 1, 'maxLength': 4096}
    job_id = {'type': 'string', 'minLength': 1, 'maxLength': 64}
    executor.add_tool(_schema(
        'start_command', 'Start a command in the background (a dev server, a watcher, a long build) and return a job_id '
        'at once: command (one shell command line) or argv; same rules and permission as run_command. It runs until it '
        'exits, stop_command, or [unicore] exits.',
        {'command': {'type': 'string', 'minLength': 1, 'maxLength': 32768},
         'argv': {'type': 'array', 'items': {'type': 'string', 'maxLength': 32768}, 'minItems': 1, 'maxItems': 256},
         'cwd': path, 'timeout': {'type': 'number', 'minimum': 1, 'maximum': 86400}}, []),
        manager.start, permission='command')
    executor.add_tool(_schema(
        'command_output', 'New output of a background job since the last call, with its status and exit code. '
        'wait (seconds) waits for new output or exit. Without job_id lists the jobs.',
        {'job_id': job_id, 'wait': {'type': 'number', 'minimum': 0, 'maximum': 30}}), manager.output)
    executor.add_tool(_schema(
        'stop_command', 'Stop a background job (its whole process group) and return its last output.',
        {'job_id': job_id}, ['job_id']), manager.stop)
    return manager
