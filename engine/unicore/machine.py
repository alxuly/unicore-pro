"""Versioned read-only JSONL bridge. No terminal output, implicit approvals or cloud setup."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import hashlib
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading

from .config import load_profile
from .engine import Agent, AgentError, TurnLimitError
from .commands import is_recognized_local_command
from .provider import ChatCompletionsProvider, ProviderError
from .sessions import SessionStore, SessionStoreError, validate_private_file, validate_private_directory
from .terminal_ui import clean
from .tools import ToolExecutor

SCHEMA_VERSION = 1
_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$')
_SESSION = re.compile(r'^[0-9a-f]{32}$')
READ_TOOLS = frozenset(('read_file', 'read_file_chunk', 'list_files', 'search_files'))
MAX_RESULT_BYTES = 65536
MAX_JSONL_LINE_BYTES = 256 * 1024


class MachineError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ReadOnlyTools:
    """An allowlist, not merely an approval callback; extensions are not exposed."""
    def __init__(self, root, *, artifacts, cancel_event):
        self.executor = ToolExecutor(root, artifacts=None, cancel_event=cancel_event,
                                     allow_write=False, allow_command=False, approve=None)

    def schemas(self):
        return [s for s in self.executor.all_schemas() if s['function']['name'] in READ_TOOLS]

    def execute(self, name, arguments):
        if name not in READ_TOOLS:
            return json.dumps({'ok': False, 'error': {'code': 'read_only',
                               'message': 'Machine bridge permits read-only tools only.'}})
        return self.executor.execute(name, arguments)


class Events:
    def __init__(self, request_id, binding_id, stream=None):
        # Invalid caller input is never reflected back into an error envelope.
        self.request_id = request_id if isinstance(request_id, str) and _ID.fullmatch(request_id) else None
        self.binding_id = binding_id if isinstance(binding_id, str) and _ID.fullmatch(binding_id) else None
        self.session_id = None
        self.sequence = 0
        self.stream = stream or sys.stdout
        self.secret = ''
        self.pending_text = ''
        self.known_calls = {}

    def marker(self):
        return next(value for value in ('[REDACTED]', '[FILTERED]', '■', '*', '?') if not self.secret or self.secret not in value)

    def safe(self, value):
        if isinstance(value, str):
            value = clean(value)
            return value.replace(self.secret, self.marker()) if self.secret else value
        if isinstance(value, dict):
            return {k: self.safe(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.safe(v) for v in value]
        return value

    def line(self, kind, **payload):
        # Redact data, not generated protocol literals/session identity. A short
        # credential coinciding with 'alpha' must not corrupt the wire schema.
        if isinstance(payload.get('call_id'), str):
            value = payload['call_id']
            if not _ID.fullmatch(value) or (self.secret and self.secret in value):
                payload['call_id'] = 'opaque-' + hashlib.sha256(value.encode('utf-8')).hexdigest()
        payload = {key: (self.safe(value) if key in ('text', 'message')
                         else clean(value) if isinstance(value, str) else value)
                   for key, value in payload.items()}
        event = dict(schema_version=SCHEMA_VERSION, type='alpha.' + kind,
                     request_id=self.request_id, binding_id=self.binding_id,
                     session_id=self.session_id, sequence=self.sequence + 1, **payload)
        return json.dumps(event, ensure_ascii=True, allow_nan=False) + '\n'

    def fits(self, kind, **payload):
        return len(self.line(kind, **payload).encode('utf-8')) <= MAX_JSONL_LINE_BYTES

    def emit(self, kind, **payload):
        line = self.line(kind, **payload)
        if len(line.encode('utf-8')) > MAX_JSONL_LINE_BYTES:
            raise MachineError('event_too_large', 'Serialized machine event exceeded the wire limit.')
        self.sequence += 1
        self.stream.write(line)
        self.stream.flush()

    def text(self, chunk='', *, flush=False):
        # Consume the first complete match, never an overlapping last match.
        # With no match, retain only the suffix that may begin a future match.
        self.pending_text += clean(chunk)
        output = []
        while self.pending_text:
            match = self.pending_text.find(self.secret) if self.secret else -1
            if match >= 0:
                output += [self.pending_text[:match], self.marker()]
                self.pending_text = self.pending_text[match + len(self.secret):]
                continue
            cut = len(self.pending_text) if flush else max(0, len(self.pending_text) - max(0, len(self.secret) - 1))
            output.append(self.pending_text[:cut])
            self.pending_text = self.pending_text[cut:]
            break
        value = ''.join(output)
        for offset in range(0, len(value), 4096):
            self.emit('text', text=value[offset:offset + 4096])

    def event(self, kind, payload):
        if kind == 'text':
            self.text(payload.get('text', ''))
        elif kind == 'assistant':
            self.text(flush=True)
        elif kind == 'tool_intent':
            self.known_calls[payload['id']] = payload['name']
            self.emit('tool', call_id=payload['id'], name=payload['name'], phase='started', status='running')
        elif kind == 'tool_result':
            try:
                result = json.loads(payload['result'])
                status = 'succeeded' if result.get('ok') is True else 'failed'
            except (ValueError, TypeError, AttributeError):
                status = 'unknown'
            self.emit('tool', call_id=payload['id'], name=payload['name'], phase='completed', status=status)
        elif kind == 'tool_uncertain':
            self.emit('tool', call_id=payload['id'], name=self.known_calls.get(payload['id'], 'unknown'),
                      phase='completed', status='uncertain')
        elif kind == 'context_compacted':
            self.emit('context_compacted', before_units=payload.get('before_units'),
                      after_units=payload.get('after_units'), results_count=len(payload.get('results', [])),
                      raw_history_preserved=payload.get('raw_history_preserved') is True)


@contextmanager
def launch_lock(state):
    """Serialize bridge binding/replay checks before the engine takes its session lease."""
    if os.name != 'posix':
        raise MachineError('unsupported_platform', 'Machine bridge requires a POSIX runtime.')
    import fcntl
    validate_private_directory(state)
    validate_private_file(state / 'machine-launch.lock')
    fd = os.open(state / 'machine-launch.lock', os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        validate_private_file(state / 'machine-launch.lock', fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MachineError('busy', 'Another machine request owns this state directory.') from None
        yield
    finally:
        os.close(fd)


def _paths(args):
    for name in ('project', 'config', 'state_dir'):
        if not getattr(args, name).is_absolute():
            raise MachineError('invalid_path', 'Project, config and state paths must be absolute.')
    project = args.project.resolve(strict=True)
    if not project.is_dir():
        raise MachineError('invalid_project', 'Project must be an existing directory.')
    state = args.state_dir.resolve()
    if state == project or project in state.parents or state in project.parents:
        raise MachineError('invalid_state', 'Read-only machine state and project must be disjoint directories.')
    return project, args.config.resolve(strict=True), state


def run_machine(args):
    events = Events(args.request_id, args.binding_id)
    cancel = threading.Event()
    stop_signal = [None]
    previous = {}
    store = None
    try:
        for value in (args.request_id, args.binding_id):
            if not _ID.fullmatch(value):
                raise MachineError('invalid_identity', 'Request and binding IDs must be safe identifiers of 1–128 characters.')
        if args.session_id is not None and not _SESSION.fullmatch(args.session_id):
            raise MachineError('invalid_session', 'Resume requires an exact 32-character session ID.')
        def stop(signum, frame):
            stop_signal[0] = signum
            cancel.set()
            raise KeyboardInterrupt()
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.getsignal(signum)
                signal.signal(signum, stop)
        project, config, state = _paths(args)
        profile = load_profile(config)
        events.secret = os.environ.get(profile.api_key_env, '') if profile.api_key_env else ''
        if events.secret and any(events.secret == value or (len(events.secret) >= 8 and events.secret in value)
                                 for value in (args.request_id, args.binding_id)):
            events.request_id = events.binding_id = None
            raise MachineError('invalid_identity', 'Caller identities must not contain configured credentials.')
        prompt = sys.stdin.read(65537) if args.prompt == '-' else args.prompt
        if not prompt or not prompt.strip() or len(prompt) > 65536:
            raise MachineError('invalid_prompt', 'Prompt must contain 1–65536 characters.')
        if is_recognized_local_command(prompt):
            raise MachineError('unsupported_local_command', 'Local slash commands require interactive chat; no task was sent and permissions are unchanged.')
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with launch_lock(state), SessionStore(state / 'sessions.sqlite3', private_files=True) as store:
            try:
                if args.session_id:
                    session = store.load(args.session_id)
                    if session['agent'] != 'AlphaMachine' or session['parent_id'] is not None:
                        raise MachineError('binding_mismatch', 'Only a machine-created root session can be resumed.')
                    if session['root'] != str(project):
                        raise MachineError('project_mismatch', 'Resume requires the original canonical project.')
                    old, new = dict(session['profile']), asdict(profile)
                    old['base_url'], new['base_url'] = old['base_url'].rstrip('/'), new['base_url'].rstrip('/')
                    if old != new:
                        raise MachineError('profile_mismatch', 'Resume requires the original model profile.')
                    history = store.events(args.session_id)
                    bindings = [e['payload'] for e in history if e['kind'] == 'machine_binding']
                    if bindings != [dict(schema_version=SCHEMA_VERSION, binding_id=args.binding_id, mode='read_only')]:
                        raise MachineError('binding_mismatch', 'Resume requires the original machine binding.')
                    if any(e['kind'] == 'machine_request' and e['payload'].get('request_id') == args.request_id for e in history):
                        raise MachineError('duplicate_request', 'Request ID was already used; inspect saved state before a new attempt.')
                    events.known_calls = {
                        call['id']: call.get('function', {}).get('name', 'unknown')
                        for message in session['messages'] if message.get('role') == 'assistant'
                        for call in message.get('tool_calls', []) if isinstance(call, dict) and isinstance(call.get('id'), str)
                    }
                    events.session_id = args.session_id
                else:
                    events.session_id = store.create(project, asdict(profile), agent='AlphaMachine')
                    store.event(events.session_id, 'machine_binding', dict(schema_version=SCHEMA_VERSION,
                                binding_id=args.binding_id, mode='read_only'))
                store.event(events.session_id, 'machine_request', {'request_id': args.request_id})
                events.emit('session', project=str(project), mode='read_only', resumed=args.session_id is not None)
                tools = ReadOnlyTools(project, artifacts=state / 'artifacts' / events.session_id, cancel_event=cancel)
                provider = ChatCompletionsProvider(profile, cancel_event=cancel)
                agent = Agent(provider, tools, store, events.session_id, cancel_event=cancel,
                              max_turns=args.max_turns, on_event=events.event)
                result = agent.run(prompt)
                events.text(flush=True)
                if (len(result.encode('utf-8')) > MAX_RESULT_BYTES
                        or len(events.safe(result).encode('utf-8')) > MAX_RESULT_BYTES
                        or not events.fits('result', text=result)):
                    store.record(events.session_id, kind='machine_error', payload={'code': 'result_too_large'}, status='failed')
                    raise MachineError('result_too_large', 'Final response exceeds the machine result limit; no successful result emitted.')
                # Do not synthesize unicore_result. Swift must validate the model's actual final text.
                events.emit('result', text=result)
                return 0
            except KeyboardInterrupt:
                # Still own the launch lock and open store; no race with a new attempt.
                if events.session_id is not None:
                    if store.load(events.session_id)['status'] in ('pending', 'running'):
                        store.record(events.session_id, kind='cancelled', payload={'request_id': args.request_id}, status='cancelled')
                raise
    except KeyboardInterrupt:
        events.pending_text = ''
        events.emit('cancelled', reason='sigterm' if stop_signal[0] == signal.SIGTERM else 'sigint')
        return 143 if stop_signal[0] == signal.SIGTERM else 130
    except TurnLimitError:
        events.pending_text = ''
        events.emit('error', code='turn_limit', message='Turn limit reached; session saved without a successful result.')
        return 3
    except MachineError as exc:
        events.pending_text = ''
        events.emit('error', code=exc.code, message=str(exc))
        return 1
    except BrokenPipeError:
        return 1
    except Exception:
        events.pending_text = ''
        events.emit('error', code='execution_failed', message='Machine request failed. Check explicit paths, profile and private session state.')
        return 1
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
