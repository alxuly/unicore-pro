"""Alpha's bounded, durable model/tool loop. Tools are never replayed on resume."""
import copy
from contextlib import ExitStack
import json
import os
from pathlib import Path
from dataclasses import dataclass
import re
import threading
import time

from .attempts import (ActionJournal, RecoveryRequired, digest, tool_spec, runtime_digest, assert_owner, continuation_executor, require_safe_approval)
from .sessions import SessionStoreError
from .execution_policy import validate_owned_policy, PolicyStartError
from .provider import ProviderError, prepare_trusted_request, complete_trusted_request, discard_trusted_request
from .compaction import (BudgetError, HISTORY_SCHEMA, HISTORY_TOOL, budget, compact_request,
                         input_units, read_tool_history, require_budget)
from .context_summary import CONTEXT_TOOL, read_context_history


@dataclass(frozen=True)
class ToolExecutionContext:
    session_id: str
    call_id: str


_PRINTED_CALL = re.compile(r'<tool_call>\s*[{<]|<function=[\w.-]+>|<parameter=[\w.-]+>')


class _CallToRedo(Exception):
    """A reply whose tool calls cannot run as written (a tool that does not exist, arguments that are not JSON): the
    turn goes on — the model sees what was wrong as a note and calls again (6.12, OpenCode: an error of one call
    is that call's result, never the end of the turn)."""

    def __init__(self, content, problems):
        super().__init__('; '.join(problems))
        self.content = content
        self.problems = problems


class AgentError(RuntimeError):
    pass


class ContextBudgetError(AgentError):
    """The request does not fit the configured window. Raised before the provider is called; before_any_request is
    True when it happened on the first request of the run, so nothing of this task reached the model or a tool."""
    def __init__(self, message, *, before_any_request=False, estimate=None, output=None, window=None):
        super().__init__(message)
        self.before_any_request = before_any_request
        self.estimate, self.output, self.window = estimate, output, window


class TurnLimitError(AgentError):
    pass


_MAX_CALLS = 32
_MAX_ARGUMENTS = 1024 * 1024
_MAX_CONTENT = 4 * 1024 * 1024
_TOOL_ID = re.compile(r'^[A-Za-z0-9_-]{1,256}$')
_TOOL_NAME = re.compile(r'^[A-Za-z0-9_-]{1,128}$')


def _extreme_share(default):
    from .extreme import anchor_share
    return anchor_share(default)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError('Nonfinite JSON number')


def _arguments(value):
    if not isinstance(value, str) or len(value) > _MAX_ARGUMENTS:
        raise AgentError('Invalid or oversized tool arguments')
    try:
        result = json.loads(value, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        json.dumps(result, allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise AgentError('Tool arguments must be complete, strict JSON') from exc
    if not isinstance(result, dict):
        raise AgentError('Tool arguments must be a JSON object')
    return result


class Agent:
    def __init__(self, provider, tools, store, session_id, *, max_turns=20,
                 cancel_event=None, on_event=None, tool_executor=None, learning=None, autonomy=None, resume_guard=None, memory=None):
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
            raise ValueError('max_turns must be a positive integer')
        self.resume_guard = resume_guard
        if resume_guard is not None and autonomy is not None:
            raise ValueError("Office resume starts in Ask without an inherited grant")
        self.provider = provider
        self.tools = tools
        self.store = store
        self.session_id = session_id
        self.max_turns = max_turns
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.on_event = on_event
        self.tool_executor = tool_executor
        self.learning = learning
        self.memory = memory      # agent-curated memory and skills (memory.py); None = off
        self.plan_mode = False    # plan_mode.py: read-only overlay, never changes permissions
        self.mode_instruction = None   # permission_modes: callable -> extra system text (YOLO+), or None
        self._owner = None
        self._goal_snapshot = None
        from .managed_workspace import scope_for,ManagedWorkspaceError
        self._managed_layout=scope_for(Path(store.load(session_id)['root']))
        if self._managed_layout is not None:
            if Path(store.path).resolve()!=self._managed_layout.state/'sessions.sqlite3':
                raise ManagedWorkspaceError('Managed Agent requires contained session state')
        self.journal = ActionJournal(store, session_id)
        self._autonomy_gate = threading.Lock()
        self.autonomy = autonomy
        self._autonomy_original = autonomy
        self._autonomy_announced = False
        if autonomy is not None:
            from .autonomy import AutonomyGrant,validate_executor
            if type(autonomy) is not AutonomyGrant:
                raise ValueError('An explicitly issued auto-edit grant is required')
            validate_executor(tools,tool_executor)
            autonomy.attach(store,session_id)

    def export_preview(self, *, session_id, project):
        from .dialogue_export import prepare_export
        return prepare_export(self, session_id=session_id, project=project)

    def export_save(self, snapshot, destination):
        from .dialogue_export import save_export
        return save_export(self, snapshot, destination)

    def context_view(self, *, session_id, project):
        from .context_view import read_context_view
        return read_context_view(self, session_id=session_id, project=project)

    def goal_view(self):
        from .goals import GoalStore
        self._managed_guard()
        value=GoalStore.view(self.store,self.session_id)
        if self._owner is not None and self._goal_snapshot is not None:
            GoalStore.validate_owned(self.store,self.session_id,self._owner,self._goal_snapshot)
            if self._goal_snapshot.revision:value['state']='active'
        return value

    def goal_command(self, command):
        from .goals import GoalStore, GoalError, DISCLOSURE, CLEAR_NOTICE
        from .sessions import SessionBusyError
        if command in ('/goal', '/goal status'):
            value=self.goal_view()
            text=value['text'] if value['text'] is not None else 'не задана'
            state={'none':'нет активной цели','staged':'ожидает следующей задачи','active':'снимок текущей задачи'}[value['state']]
            return 'Цель: '+text+'\nРевизия: '+str(value['revision'])+' · '+state+'\n'+value['future_model_disclosure']+'\n'+value['clear_disclaimer']
        if command == '/goal clear':text=None
        elif isinstance(command,str) and command.startswith('/goal set '):text=command[len('/goal set '):]
        else:raise GoalError('Используйте /goal, /goal set ТЕКСТ или /goal clear.')
        if not self._autonomy_gate.acquire(blocking=False):
            raise SessionBusyError('Цель можно менять только между задачами.')
        try:
            self._managed_guard()
            with self.store.lease(self.session_id) as lease, ExitStack() as guards:
                if self.resume_guard is not None:
                    guards.enter_context(self.resume_guard(self.store,self.session_id,lease))
                GoalStore.change_owned(self.store,self.session_id,lease,text)
            return CLEAR_NOTICE if text is None else 'Цель сохранена для следующей явной задачи. '+DISCLOSURE
        finally:self._autonomy_gate.release()

    def autonomy_view(self):
        if self.autonomy is None:
            return {'schema_version':1,'mode':'ask','scope':'none','paths':[],
                    'path_count':0,'grant_id':None,'commands_autoapproved':False,
                    'search_first':'not_requested'}
        return self.autonomy.public_view()

    def select_autonomy(self, grant):
        from .autonomy import AutonomyGrant,AutonomyError,validate_executor
        if not self._autonomy_gate.acquire(blocking=False):
            raise AutonomyError('Autonomy can only change while the Agent is idle')
        try:
            if grant is not None:
                if type(grant) is not AutonomyGrant:
                    raise AutonomyError('An explicitly issued auto-edit grant is required')
                validate_executor(self.tools,self.tool_executor)
                grant.attach(self.store,self.session_id)
            else:
                # Revocation is safe even if its journal write subsequently fails.
                self.autonomy=self._autonomy_original=None
                self._autonomy_announced=False
            payload=grant.public_view() if grant is not None else self.autonomy_view()
            with self.store.lease(self.session_id) as lease:
                owner=self.journal.claim(lease)
                try:
                    self.store.record(self.session_id,kind='autonomy.selected',payload=payload,owner=owner)
                    self._notify('autonomy.selected',payload)
                    with self.store._lock:assert_owner(self.store,owner)
                finally:self.journal.close(owner)
            self.autonomy=self._autonomy_original=grant
            self._autonomy_announced=True
            return self.autonomy_view()
        finally:self._autonomy_gate.release()

    def set_plan_mode(self, on):
        """Plan-only mode; the person switches it, and it applies from the next tool call or request.
        Permissions and grants are left untouched."""
        if type(on) is not bool:
            raise ValueError('plan mode is on or off')
        self.plan_mode = on

    def _managed_guard(self):
        if self._managed_layout is not None:self._managed_layout.validate()

    def _continuation_spec(self, row):
        if self._managed_layout is not None:
            raise RecoveryRequired('Prepared-action continuation is unavailable in managed copies')
        from .tools import ToolExecutor
        if row['kind'] != 'tool' or not row['runtime_hash'] or self.tool_executor is not None:
            raise RecoveryRequired('Continuation is unavailable for this executor')
        with self.store._lock:
            root = self.store._db.execute('SELECT root FROM v2_sessions WHERE id=?', (self.session_id,)).fetchone()[0]
        core = continuation_executor(self.tools)
        if core is None or str(core.root) != root:
            raise RecoveryRequired('Continuation project/executor changed')
        args = _arguments(row['arguments'])
        require_safe_approval(args)
        listed = self.tools.all_schemas() if hasattr(self.tools, 'all_schemas') else self.tools.schemas()
        schema = next((item for item in listed if item['function']['name'] == row['tool_name']), None)
        if schema is None:
            raise RecoveryRequired('Continuation tool unavailable')
        spec = tool_spec(self.tools,row['tool_name'],args,schema,row['binding'])
        if any(spec[key] != row[key] for key in ('runtime_hash','schema_hash','request_hash')):
            raise RecoveryRequired('Continuation tool contract changed')
        return args

    # --- context budget calibration -------------------------------------------------------------
    # The budget counts UTF-8 bytes against a window configured in tokens. When the endpoint reports
    # prompt_tokens for a request whose byte size we know, the real bytes-per-token of THIS model on THIS
    # conversation is measured, and later budgets use it (with a margin, never above 3x, never rising).
    # Without usage data two bytes count as one token (_UNCALIBRATED_BYTES_PER_TOKEN), still below real ratios.
    _CALIBRATION_MARGIN = 0.85
    _CALIBRATION_CAP = 3.0
    _UNCALIBRATED_BYTES_PER_TOKEN = 2.0

    def _budget_profile(self, profile):
        # Before the endpoint has reported usage, assume 2 UTF-8 bytes per token: still below real ratios
        # (about 3.5-4 for English and code, 5+ for Cyrillic), but no longer one byte = one token, which refused
        # a ~60k-character Russian message at a 131k window in a fresh session.
        factor = getattr(self, '_bytes_per_token', self._UNCALIBRATED_BYTES_PER_TOKEN)
        if not isinstance(profile, dict):
            return profile
        window, output = profile.get('context_window', 32768), profile.get('max_output', 4096)
        if (isinstance(window, bool) or not isinstance(window, int) or isinstance(output, bool) or not isinstance(output, int)):
            return profile
        if getattr(getattr(self, 'provider', None), 'follow_settings', False):
            from .runtime_settings import output_limit
            # the room an answer needs is kept free: what was asked, but not more than a quarter of the window
            # (6.12: the request itself fits its limit into what the window leaves — the 32k floor is not reserved)
            output = min(output_limit(output, profile.get('base_url')), max(256, output, window // 4), max(256, window // 2))
        window = self._effective_window(profile)
        factor = max(1.0, factor)
        scaled = dict(profile)
        scaled['context_window'], scaled['max_output'] = int(window * factor), int(output * factor)
        return scaled

    def _effective_window(self, profile):
        """The window requests are planned for: the person's /window choice or the profile's, never above what the
        server refused before."""
        if not isinstance(profile, dict):
            return None
        window = profile.get('context_window', 32768)
        if isinstance(window, bool) or not isinstance(window, int):
            return window
        from .context_limits import chosen
        key = (profile.get('base_url'), profile.get('model'))
        cache = self.__dict__.setdefault('_window_chosen', {})
        if key not in cache:
            try:
                cache[key] = chosen(self.store.path.parent, *key)
            except Exception:  # noqa: BLE001
                cache[key] = None
        window = cache[key] or window
        limit = self._window_limit(profile)
        return limit if limit and limit < window else window

    def effective_window(self):
        """The current model's window for the interface (top bar, /window)."""
        profile = getattr(getattr(self, 'provider', None), 'profile', None)
        if profile is None:
            return None
        from dataclasses import asdict
        try:
            return self._effective_window(asdict(profile))
        except Exception:  # noqa: BLE001
            return getattr(profile, 'context_window', None)

    def forget_windows(self):
        """After /window: read the choice and the learned limit again."""
        self.__dict__.pop('_window_chosen', None)
        self.__dict__.pop('_window_limits', None)
        meter = getattr(self, '_context_meter', None)
        if isinstance(meter, dict):
            meter['window'] = self.effective_window()

    def _window_limit(self, profile):
        """The window this endpoint and model really accept, if a refusal taught it (context_limits.py)."""
        from .context_limits import learned
        key = (profile.get('base_url'), profile.get('model'))
        self._window_key = key
        cache = self.__dict__.setdefault('_window_limits', {})
        if key not in cache:
            try:
                cache[key] = learned(self.store.path.parent, *key)
            except Exception:  # noqa: BLE001 - a missing note only means no limit learned yet
                cache[key] = None
            probe = getattr(self, '_probe_ollama', None)
            if callable(probe):
                probe(key)
        return cache[key]

    def _probe_ollama(self, key):
        """Once per model, off the caller's thread: an Ollama model's own num_ctx becomes the limit (the window never
        goes above what the server really keeps)."""
        asked = self.__dict__.setdefault('_ollama_asked', set())
        if key in asked:
            return
        asked.add(key)
        from .context_limits import looks_like_ollama
        if not looks_like_ollama(*key):
            return                           # other servers are never sent requests they did not ask for

        def probe():
            from .context_limits import ollama_window
            value = ollama_window(*key)
            if value:
                limits = self.__dict__.setdefault('_window_limits', {})
                limits[key] = min(value, limits.get(key) or value)
        threading.Thread(target=probe, name='unicore-ollama-window', daemon=True).start()

    def _learn_window(self, exc):
        """A refusal that names the model's real window: remember it for this and later sessions."""
        from .context_limits import limit_from_error, remember
        limit = limit_from_error(str(exc))
        key = getattr(self, '_window_key', None)
        if limit is None or key is None:
            return
        self.__dict__.setdefault('_window_limits', {})[key] = min(limit, self._window_limits.get(key) or limit)
        try:
            remember(self.store.path.parent, key[0], key[1], limit)
        except Exception:  # noqa: BLE001
            pass

    def _calibrate(self, messages, schemas, usage, profile):
        tokens = usage.get('prompt_tokens') if isinstance(usage, dict) else None
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 200:
            return
        try:
            units = input_units(messages, schemas)
        except (TypeError, ValueError):
            return
        measured = min(self._CALIBRATION_CAP, max(1.0, self._CALIBRATION_MARGIN * units / tokens))
        self._bytes_per_token = min(self._bytes_per_token, measured) if getattr(self, '_calibrated', False) else measured
        self._calibrated = True
        window = self._effective_window(profile) if isinstance(profile, dict) else None
        self._context_meter = {'prompt_tokens': tokens, 'window': window if isinstance(window, int) and not isinstance(window, bool) else None,
                               'bytes_per_token': round(self._bytes_per_token, 2), 'units': units}

    def context_meter(self):
        """Last measured prompt size for the UI. Before this run's first answer (a resumed session), the size the
        model reported for the session's last answer — its prompt plus that answer — so the bar is not «0/131k»
        over a long history (25.11)."""
        meter = getattr(self, '_context_meter', None)
        if isinstance(meter, dict):
            return dict(meter)
        if '_stored_meter' not in self.__dict__:
            self._stored_meter = None
            try:
                with self.store._lock:
                    row = self.store._db.execute(
                        "SELECT payload FROM v2_events WHERE session_id=? AND kind='assistant' ORDER BY seq DESC LIMIT 1",
                        (self.session_id,)).fetchone()
                usage = (json.loads(row[0]) or {}).get('usage') if row else None
                if isinstance(usage, dict):
                    total = sum(value for value in (usage.get('prompt_tokens'), usage.get('completion_tokens'))
                                if type(value) is int and value >= 0)
                    if total:
                        self._stored_meter = {'prompt_tokens': total, 'window': None, 'stored': True}
            except Exception:  # noqa: BLE001 - a display aid
                self._stored_meter = None
        return dict(self._stored_meter) if isinstance(self._stored_meter, dict) else None

    def _provider_failed(self, action_id, exc):
        """Record what the client observed, then close the model request as "unknown, acknowledged": it ran no tools,
        so the session is not blocked and the person may send again — also when the person stopped it with Ctrl-C
        (25.11: after Ctrl-C the next message was refused until a /recover dialog was answered, which read as
        «Ctrl-C does not stop anything»)."""
        self._learn_window(exc)
        try:
            self.journal.provider_failure_note(self._owner, action_id, str(exc)[:240])
        except (SessionStoreError, ValueError, OSError):
            pass
        try:
            self.journal.acknowledge_provider_failure(self._owner, action_id)
        except Exception:  # noqa: BLE001 - if closing fails, /recover stays available as before
            pass

    def action_recovery_view(self):
        self._managed_guard()
        view = self.journal.view()
        if self._managed_layout is not None:
            reason='Prepared-action continuation is unavailable in managed copies; discard or inspect without replay.'
            view['continuation_unavailable_reason']=reason
            for item in view['actions']:
                item['can_continue']=False
                if item['kind']=='tool' and item['state']=='prepared':item['continuation_unavailable_reason']=reason
            return view
        for item in view['actions']:
            if item['kind'] == 'tool' and item['state'] == 'prepared':
                try:
                    row = self.journal.selected(item['action_id'],item['fingerprint'])
                    self._continuation_spec(row)
                    with self.store._lock:
                        self.journal._prior_complete(row)
                    item['can_continue'] = True
                except (ValueError, RuntimeError):
                    pass
        return view

    def resolve_action(self, action_id, expected_fingerprint, *, resolution):
        self._managed_guard()
        # Explicit local resolution records NOT_EXECUTED or UNKNOWN, never invokes anything.
        with self.store.lease(self.session_id) as lease:
            owner = self.journal.claim(lease)
            try:
                return self.journal.resolve(owner,action_id,expected_fingerprint,resolution)
            finally:
                self.journal.close(owner)

    def continue_prepared(self, action_id, expected_fingerprint, *, approve):
        self._managed_guard()
        if self._managed_layout is not None:
            raise RecoveryRequired('Prepared-action continuation is unavailable in managed copies')
        from .tools import ToolExecutor
        if not callable(approve):
            raise RecoveryRequired('Fresh explicit action approval is required')
        with self.store.lease(self.session_id) as lease:
            owner = self.journal.claim(lease)
            try:
                self._cancelled()
                row = self.journal.selected(action_id,expected_fingerprint)
                if row['state'] != 'prepared':
                    raise RecoveryRequired('Only a prepared action can continue')
                args = self._continuation_spec(row)
                with self.store._lock:
                    self.journal._prior_complete(row)
                # Always ask; existing broad allow flags are not fresh recovery approval.
                approved = approve(row['tool_name'],copy.deepcopy(args)) is True
                self._cancelled()
                if not approved:
                    return {'schema_version':1,'action_id':action_id,'state':'prepared','executed':False}
                row = self.journal.selected(action_id,expected_fingerprint)
                args = self._continuation_spec(row)
                intent = {'id':row['call_id'],'name':row['tool_name'],'arguments':copy.deepcopy(args)}
                self.journal.start(owner,action_id,expected_fingerprint,event=('tool_intent',intent))
                # New builtin executor only. No restoration of saved permissions or custom handlers.
                core = continuation_executor(self.tools)
                if core is None:
                    raise RecoveryRequired('Continuation executor changed')
                executor = ToolExecutor(core.root,allow_write=core.allow_write,
                    allow_command=core.allow_command,approve=lambda name,value:
                        name == row['tool_name'] and value == args,
                    artifacts=core.artifacts,cancel_event=self.cancel_event)
                result = executor.execute(row['tool_name'],copy.deepcopy(args))
                self.journal.complete(owner,action_id,result)
                return {'schema_version':1,'action_id':action_id,'state':'completed','executed':True}
            finally:
                self.journal.close(owner)

    def personal_propose(self, key, value):
        self._managed_guard()
        if self.learning is None:
            raise ValueError('Личные настройки недоступны для этого исполнителя.')
        return self.learning.personal.propose(key, value)

    def personal_view(self):
        if self.learning is None:
            raise ValueError('Личные настройки недоступны для этого исполнителя.')
        return self.learning.personal.snapshot(self.learning.enabled)

    def personal_action(self, action, identifier, expected_fingerprint):
        self._managed_guard()
        if self.learning is None:
            raise ValueError('Личные настройки недоступны для этого исполнителя.')
        if not isinstance(expected_fingerprint, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_fingerprint):
            raise ValueError('Откройте свежую карточку настройки перед действием.')
        return self.learning.personal.change(action, identifier, expected_fingerprint)

    def learning_action(self, action, identifier, expected_fingerprint):
        self._managed_guard()
        if self.learning is None:
            raise ValueError("Уроки недоступны для этого исполнителя.")
        return self.learning.action(action, identifier, expected_fingerprint)

    def learning_view(self):
        if self.learning is None:
            raise ValueError("Уроки недоступны для этого исполнителя.")
        return self.learning.view()

    def learning_command(self, command):
        self._managed_guard()
        if self.learning is None:
            raise ValueError("Уроки недоступны для этого исполнителя.")
        return self.learning.command(command)

    def _notify(self, kind, payload):
        self._managed_guard()
        if self.on_event is not None:
            self.on_event(kind, copy.deepcopy(payload))
        self._managed_guard()

    def _record(self, kind, payload, *, message=None, status=None):
        self._managed_guard()
        if self._owner is None:
            raise RecoveryRequired('An active attempt is required for Agent writes')
        self.store.record(self.session_id, kind=kind, payload=payload, message=message, status=status, owner=self._owner)
        self._notify(kind, payload)

    def _before_invoke(self):
        self._cancelled()
        with self.store._lock:
            assert_owner(self.store,self._owner)
        from .goals import GoalStore
        GoalStore.validate_owned(self.store,self.session_id,self._owner,self._goal_snapshot)

    def _cancelled(self):
        self._managed_guard()
        if self.cancel_event.is_set():
            raise KeyboardInterrupt()

    def _thought(self, chunk):
        """The model's reasoning as it arrives: shown by the interface, not written to the journal or the history."""
        self._cancelled()
        if isinstance(chunk, str) and chunk:
            self._notify('thought', {'text': chunk})

    def _text(self, chunk, owner=None):
        if not isinstance(chunk, str):
            raise AgentError('Provider returned an invalid text chunk')
        self._cancelled()
        token = owner if owner is not None else self._owner
        if token is None:
            raise RecoveryRequired('An active attempt is required for Agent writes')
        # The answer is kept in pieces of a fifth of a second, not a commit per streamed token: on Windows every
        # commit of the session file is a journal written, synced and deleted, 10-30 ms behind the antivirus —
        # a fast model's stream used to wait on the disk and the window lagged behind it. The window still
        # gets every token at once; the piece is kept before anything else is written (_flush_text).
        pending = getattr(self, '_pending_text', None)
        if pending is not None and pending[0] is not token:
            self._flush_text()
            pending = None
        if pending is None:
            pending = self._pending_text = [token, [], time.monotonic(), 0]
        pending[1].append(chunk)
        pending[3] += len(chunk)
        self._notify('text', {'text':chunk})
        if time.monotonic() - pending[2] >= 0.2 or pending[3] >= 4096:
            self._flush_text()

    def _flush_text(self, quiet=False):
        pending = getattr(self, '_pending_text', None)
        self._pending_text = None
        if not pending or not pending[1]:
            return
        try:
            self.store.record(self.session_id, kind='text', payload={'text': ''.join(pending[1])}, owner=pending[0])
        except Exception:
            if not quiet:
                raise

    def _repair(self, messages):
        """Close a trailing interrupted assistant batch, without executing it.

        Reject corrupt/interleaved histories instead of sending invalid tool
        sequences to the provider. A missing outcome always means uncertain.
        """
        pending = {}
        used = set()
        for message in messages:
            role = message.get('role')
            if role == 'tool':
                identifier = message.get('tool_call_id')
                if identifier not in pending:
                    raise AgentError('Session contains an orphan or duplicate tool result')
                del pending[identifier]
                continue
            if pending:
                raise AgentError('Session contains an interleaved incomplete tool batch')
            if role == 'assistant':
                for call in message.get('tool_calls', []):
                    identifier = call.get('id')
                    if not isinstance(identifier, str) or not _TOOL_ID.fullmatch(identifier) or identifier in used:
                        raise AgentError('Session contains an invalid or reused tool ID')
                    used.add(identifier)
                    pending[identifier] = call
        if pending and self._owner is not None:
            for call in pending.values():
                self.journal.import_legacy_unknown(self._owner, call)
            raise RecoveryRequired('Interrupted actions require explicit recovery; no action was replayed')
        for identifier in pending:
            result = {'role': 'tool', 'tool_call_id': identifier,
                      'content': json.dumps({'ok': False, 'error': {
                          'code': 'uncertain',
                          'message': 'Previous execution outcome is uncertain after interruption. '
                                     'This tool was not replayed; inspect actual state before taking further action.'}})}
            self._record('tool_uncertain', {'id': identifier}, message=result)
            messages.append(result)
        return used

    def _completion(self, completion, used, schemas):
        content = getattr(completion, 'content', None)
        calls = getattr(completion, 'tool_calls', None)
        if not isinstance(content, str) or len(content) > _MAX_CONTENT:
            raise AgentError('Provider returned invalid or oversized assistant content')
        if not isinstance(calls, (list, tuple)) or len(calls) > _MAX_CALLS:
            raise AgentError('Provider returned invalid or excessive tool calls')
        known = {schema.get('function', {}).get('name') for schema in schemas} | set(getattr(self, '_deferred_now', None) or ())
        normalized = []
        arguments = []
        batch = set()
        problems = []
        for call in calls:
            identifier = getattr(call, 'id', None)
            name = getattr(call, 'name', None)
            if not isinstance(identifier, str) or not _TOOL_ID.fullmatch(identifier):
                raise AgentError('Provider returned an invalid tool ID')
            if identifier in used or identifier in batch:
                raise AgentError('Provider reused a tool ID')
            if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name) or name not in known:
                from .tools import unknown_tool_hint
                problems.append('No tool named "%s" is available. %s' % (str(name)[:80], unknown_tool_hint(name, sorted(known))))
                continue
            raw = getattr(call, 'arguments', None)
            try:
                args = _arguments(raw)
            except AgentError as exc:
                shown = raw[:2048] if isinstance(raw, str) else repr(raw)[:2048]
                problems.append('The input of "%s" could not be parsed as a JSON object (%s), so the call was not '
                                'executed. Reissue the call with valid JSON arguments. What you sent: %s' % (name, exc, shown))
                continue
            batch.add(identifier)
            normalized.append({'id': identifier, 'type': 'function',
                               'function': {'name': name, 'arguments': call.arguments}})
            arguments.append(args)
        if problems:
            raise _CallToRedo(content, problems)
        used.update(batch)
        message = {'role': 'assistant', 'content': content}
        if normalized:
            message['tool_calls'] = normalized
        return message, arguments

    def _budget_failure(self, exc, messages, schemas, profile):
        try:
            window, output = budget(profile)
            estimate = input_units(messages, schemas)
        except BudgetError:
            window = output = estimate = None
        return ContextBudgetError(str(exc), before_any_request=getattr(self, '_turn_index', 1) == 0,
                                  estimate=estimate, output=output, window=window)

    def _context_budget(self, messages, schemas, profile):
        try:
            return require_budget(messages, schemas, profile)
        except BudgetError as exc:
            raise self._budget_failure(exc, messages, schemas, profile) from None

    def compact_now(self, focus=''):
        """Manual /compact between tasks (context_summary.py); the durable history is never changed."""
        from .context_summary import compact_now
        return compact_now(self, focus)

    def _compact_view(self, messages, view, schemas, profile, budget_profile):
        # Semantic compaction (context_summary.py) for main sessions that were given a Compactor.
        compactor = getattr(self, 'compaction', None)
        if compactor is None:
            return view, None, schemas
        return compactor.view(self, messages, view, schemas, profile, budget_profile)

    def _request_view(self, messages, schemas, profile, history_enabled, index_map=None):
        current_schemas = list(schemas)
        if history_enabled:
            current_schemas.append(HISTORY_SCHEMA)
        try:
            require_budget(messages, current_schemas, profile)
            return messages, current_schemas, history_enabled
        except BudgetError:
            if not history_enabled:
                current_schemas.append(HISTORY_SCHEMA)
            try:
                view, changes = compact_request(messages, current_schemas, profile, index_map=index_map)
            except BudgetError as exc:
                raise self._budget_failure(exc, messages, current_schemas, profile) from None
            # Only an event is appended. Durable messages are never replaced by markers.
            if changes:
                self._record('context_compacted', {'results': changes,
                             'before_units': input_units(messages, current_schemas),
                             'after_units': input_units(view, current_schemas), 'raw_history_preserved': True})
            return view, current_schemas, True

    def run(self, prompt, *, goal_context=None):
        from .sessions import SessionBusyError
        if not self._autonomy_gate.acquire(blocking=False):
            raise SessionBusyError('Agent is already running or changing autonomy')
        try:return self._run(prompt, goal_context=goal_context)
        finally:self._autonomy_gate.release()

    def _decorate_request(self, request_messages, request_schemas, budget_profile, prompt, row):
        """Request-view additions for one model request: lessons, memory, the office note, the turn hint and the
        mode instructions. Each optional part is dropped when it would not fit the context budget; the durable
        history never changes."""
        from .extreme import elide as _extreme_elide
        request_messages = _extreme_elide(request_messages)     # /extreme: old bulky tool results cut (request only)
        if self.learning is not None:
            memory_view = self.learning.request_view(request_messages, prompt)
            try:
                require_budget(memory_view, request_schemas, budget_profile)
            except BudgetError:
                self._record('learning_context_skipped', {'reason': 'context_budget'})
            else:
                request_messages = memory_view
        if self.memory is not None:
            # Appended to the system prompt and frozen for the run: a stable prefix between requests.
            memory_view = self.memory.request_view(request_messages)
            try:
                require_budget(memory_view, request_schemas, budget_profile)
            except BudgetError:
                self._record('memory_context_skipped', {'reason': 'context_budget'})
            else:
                request_messages = memory_view
            # A long conversation: the memory again next to the latest message (memory.anchor_view), request only.
            window = budget_profile.get('context_window') if isinstance(budget_profile, dict) else None
            anchor = getattr(self.memory, 'anchor_view', None)
            from .runtime_settings import get as _setting
            if callable(anchor) and _setting('memory_anchor') and type(window) is int and window > 0 \
                    and input_units(request_messages, request_schemas) / 3.2 >= window * _extreme_share(getattr(self.memory, 'anchor_share', 0.4)):
                anchored = anchor(request_messages)
                try:
                    require_budget(anchored, request_schemas, budget_profile)
                except BudgetError:
                    pass
                else:
                    request_messages = anchored
        note = getattr(self.tools, 'request_note', None)
        note = note(row['profile']) if callable(note) else None
        if isinstance(note, str) and note and request_messages and request_messages[0].get('role') == 'system' \
                and isinstance(request_messages[0].get('content'), str):
            # Office workflow guidance for the current mode (mode_tools.py): request view only.
            noted = [dict(request_messages[0], content=request_messages[0]['content'] + '\n\n' + note)] + list(request_messages[1:])
            try:
                require_budget(noted, request_schemas, budget_profile)
            except BudgetError:
                self._record('mode_note_skipped', {'reason': 'context_budget'})
            else:
                request_messages = noted
        if getattr(self.provider, 'follow_settings', False):
            # Request-only notes, dropped when they do not fit: the tone (tone.py, «Адаптивность» in /settings) and
            # how to work at full strength (/rage, rage.py).
            from .rage import note as rage_note
            from .extreme import note as extreme_note
            from .secure import note as secure_note
            from .tone import note as tone_note
            style_state = getattr(self.memory, 'state', None) if getattr(self.memory, 'enabled', False) else None
            text = '\n\n'.join(part for part in (secure_note(), extreme_note(), rage_note()) if part)
            toned = tone_note(style_state)       # its counters grow with every message: at the end (6.12, the cache)
            if toned:
                from .tail_note import attach
                noted = attach(request_messages, toned)
                try:
                    require_budget(noted, request_schemas, budget_profile)
                except BudgetError:
                    self._record('mode_note_skipped', {'reason': 'context_budget', 'note': 'tone'})
                else:
                    request_messages = noted
            if text and request_messages and request_messages[0].get('role') == 'system' \
                    and isinstance(request_messages[0].get('content'), str):
                raged = [dict(request_messages[0], content=request_messages[0]['content'] + '\n\n' + text)] + list(request_messages[1:])
                try:
                    require_budget(raged, request_schemas, budget_profile)
                except BudgetError:
                    self._record('mode_note_skipped', {'reason': 'context_budget'})
                else:
                    request_messages = raged
        hint = getattr(self.tools, 'turn_hint', None)
        if callable(hint):
            hinted = hint(request_messages)
            if hinted is not request_messages:
                try:
                    require_budget(hinted, request_schemas, budget_profile)
                except BudgetError:
                    self._record('mode_note_skipped', {'reason': 'context_budget'})
                else:
                    request_messages = hinted
        if self.autonomy is not None and self.autonomy.mode=='yolo_plus':
            from .autonomy import PLUS_INSTRUCTION
            request_messages=list(request_messages)
            request_messages.insert(1,{'role':'system','content':PLUS_INSTRUCTION})
        elif callable(self.mode_instruction) and isinstance(self.mode_instruction(), str):
            instructed=list(request_messages)
            instructed.insert(1,{'role':'system','content':self.mode_instruction()})
            try:
                require_budget(instructed, request_schemas, budget_profile)
            except BudgetError:   # optional guidance: a small window keeps the task, not the note
                self._record('mode_note_skipped', {'reason': 'context_budget', 'note': 'mode_instruction'})
            else:
                request_messages=instructed
        if self.plan_mode:
            from .plan_mode import INSTRUCTION as PLAN_INSTRUCTION
            request_messages=list(request_messages)
            request_messages.insert(1,{'role':'system','content':PLAN_INSTRUCTION})
        request_messages = self._with_reasoning(request_messages, request_schemas, budget_profile)
        # Out of a circle (loop_guard.py): the same call with the same result again → a note at the end of it
        from .loop_guard import request_view as _loop_view
        looped = _loop_view(request_messages)
        if looped is not request_messages:
            try:
                require_budget(looped, request_schemas, budget_profile)
            except BudgetError:
                pass
            else:
                self._record('loop_noted', {})
                request_messages = looped
        return request_messages


    def _with_reasoning(self, request_messages, request_schemas, budget_profile):
        """6.12 (a friend's review, OpenCode): inside a turn the model gets its own reasoning back with each of its tool
        calls (reasoning_content) — it keeps its plan between steps, and a llama.cpp server keeps its cache, which holds
        exactly what the model generated. Only this turn (the chat templates drop earlier turns' reasoning anyway), only
        one's own server (a hosted API may refuse the field); UNICORE_KEEP_REASONING=0 turns it off."""
        kept = getattr(self, '_turn_reasoning', None)
        if not kept or os.environ.get('UNICORE_KEEP_REASONING') == '0':
            return request_messages
        profile = getattr(getattr(self, 'provider', None), 'profile', None)
        base = getattr(profile, 'base_url', None) or (budget_profile.get('base_url') if isinstance(budget_profile, dict) else '')
        from urllib.parse import urlsplit
        from .config import is_loopback
        try:
            if not is_loopback(urlsplit(str(base or '')).hostname or ''):
                return request_messages
        except ValueError:
            return request_messages
        view, changed = list(request_messages), False
        for index, message in enumerate(view):
            calls = message.get('tool_calls') if isinstance(message, dict) and message.get('role') == 'assistant' else None
            thought = kept.get(calls[0].get('id')) if calls and isinstance(calls[0], dict) else None
            if thought and 'reasoning_content' not in message:
                view[index] = dict(message, reasoning_content=thought)
                changed = True
        if not changed:
            return request_messages
        try:
            require_budget(view, request_schemas, budget_profile)
        except BudgetError:
            return request_messages
        return view

    def _run(self, prompt, *, goal_context=None):
        self._redos = 0            # calls sent back to the model in this turn (_CallToRedo)
        self._turn_reasoning = {}  # tool call id → the reasoning that led to it, this turn only (_with_reasoning)
        self._length_redos = 0     # answers cut at the output limit and continued in this turn
        if goal_context is not None:
            from .goal_run import GoalRunContext, _ISSUED
            if type(goal_context) is not GoalRunContext or goal_context not in _ISSUED:
                raise AgentError('Unissued goal run context')
        self._managed_guard()
        if not isinstance(prompt, str):
            raise AgentError('Prompt must be text')
        with self.store.lease(self.session_id) as lease, ExitStack() as resume_resources:
            if self.resume_guard is not None:
                resume_resources.enter_context(self.resume_guard(self.store, self.session_id, lease))
            self._owner = self.journal.claim(lease)
            model_router = getattr(self.tools, 'model_router', None)
            policy_guard_done = policy_refused = False
            prepared_request = None
            try:
                validate_owned_policy(self.tools, self.store, self._owner)
                policy_guard_done = True
                try:
                    self.journal.import_legacy_provider(self._owner)
                    if self.journal.close_stale_provider_requests(self._owner):
                        self._record('stale_requests_closed', {})
                    self.journal.require_resolved()
                    row = self.store.load(self.session_id)
                    messages = row['messages']
                    from .goals import GoalStore
                    self._goal_snapshot = GoalStore.snapshot_owned(self.store,self.session_id,self._owner)
                    used = self._repair(messages)
                    if goal_context is not None:goal_context.attach(self)
                except RecoveryRequired as exc:
                    exc.prompt_not_persisted = True
                    raise
                from .prompts import system_prompt, updated_office_guidance
                if not messages:
                    profile = row['profile'] if isinstance(row['profile'], dict) else {}
                    message = {'role': 'system', 'content': system_prompt(row['root'], self._effective_window(profile) or profile.get('context_window', 32768))}
                    self._record('system', {}, message=message)
                    messages.append(message)
                else:
                    messages[0] = updated_office_guidance(messages[0], row['root'])
                if self.autonomy is not None and not self._autonomy_announced:
                    self._record('autonomy.selected',self.autonomy.public_view())
                    self._before_invoke()
                    self._autonomy_announced=True
                self._cancelled()
                message = {'role': 'user', 'content': prompt}
                running_payload = {'agent': row['agent']}
                if self._goal_snapshot is not None and self._goal_snapshot.revision:
                    running_payload['goal_snapshot'] = self._goal_snapshot.receipt()
                if goal_context is not None:running_payload['goal_run']=goal_context.contract
                self._record('running', running_payload, message=message, status='running')
                if goal_context is not None:goal_context.begin()
                messages.append(message)
                goal_user_index = len(messages)-1
                if model_router is not None and goal_context is None:
                    # Per-turn model of the same endpoint (model_router.py); the session profile stays pinned.
                    receipt = model_router.begin(self.provider, prompt)
                    if receipt is not None:
                        self._record('model.route', receipt)
                schemas = self.tools.schemas()
                if goal_context is not None:schemas=goal_context.schemas(schemas)
                deferred = self.tools.deferred_schemas() if hasattr(self.tools, 'deferred_schemas') else []
                if goal_context is not None and deferred:deferred=goal_context.schemas(deferred)
                self._deferred_now = {item['function']['name']: item for item in deferred}
                if any(item.get('function', {}).get('name') in (HISTORY_TOOL, CONTEXT_TOOL) for item in schemas):
                    raise AgentError('Reserved history tool name conflicts with an executor tool')
                history_enabled = any(call.get('function', {}).get('name') == HISTORY_TOOL
                                      for message in messages if message.get('role') == 'assistant'
                                      for call in message.get('tool_calls', []))
                for turn in range(self.max_turns):
                    self._turn_index = turn
                    self._cancelled()
                    steer = getattr(self, 'steer_source', None)
                    if turn and goal_context is None and callable(steer):
                        # Messages the person sent «after the current step» (message_queue ▸): between two model
                        # requests, after the tool results — they stay in the history right here.
                        for text in steer() or ():
                            if isinstance(text, str) and text.strip():
                                steered = {'role': 'user', 'content': text}
                                self._record('user.steer', {'chars': len(text)}, message=steered)
                                messages.append(steered)
                                self._notify('user.steer.shown', {'text': text})
                    if turn and hasattr(self.tools, 'deferred_schemas'):
                        # load_tools (or a direct call) in the previous step: send those descriptions from now on
                        schemas = self.tools.schemas()
                        if goal_context is not None:schemas=goal_context.schemas(schemas)
                        deferred = self.tools.deferred_schemas()
                        if goal_context is not None and deferred:deferred=goal_context.schemas(deferred)
                        self._deferred_now = {item['function']['name']: item for item in deferred}
                    GoalStore.validate_owned(self.store,self.session_id,self._owner,self._goal_snapshot)
                    goal_messages = (self._goal_snapshot.request_view(messages,goal_user_index)
                                     if self._goal_snapshot is not None else messages)
                    budget_profile = self._budget_profile(row['profile'])
                    goal_messages, index_map, turn_schemas = self._compact_view(
                        messages, goal_messages, schemas, row['profile'], budget_profile)
                    request_messages, request_schemas, history_enabled = self._request_view(
                        goal_messages, turn_schemas, budget_profile, history_enabled, index_map)
                    # Compact durable history before adding virtual lessons so raw-history
                    # indexes remain valid. Optional memory must never crowd out the task.
                    request_messages = self._decorate_request(request_messages, request_schemas, budget_profile, prompt, row)
                    self._context_budget(request_messages, request_schemas, budget_profile)
                    # Turn extras (turn_extras.py): images of this message and labelled hook output, request view
                    # only; they bring their own conservative budget check. Never stored in the history.
                    extras, extended = getattr(self, 'request_extras', None), False
                    if callable(extras):
                        try:
                            viewed = extras(self, request_messages, request_schemas, budget_profile)
                        except BudgetError as exc:
                            raise self._budget_failure(exc, request_messages, request_schemas, budget_profile) from None
                        extended = viewed is not request_messages
                        request_messages = viewed
                    routed = None
                    if turn == 0 and goal_context is None and not self.plan_mode:
                        # Auto-office (ultra_router.py): unicore itself writes the turn's first step, delegate_tasks
                        # calls for a clearly parallel request. Journaled and executed like a model's reply.
                        auto = getattr(self.tools, 'auto_route', None)
                        routed = auto(prompt, request_schemas) if callable(auto) else None
                        if routed is not None:
                            self._record('ultra.auto_route', dict(routed.receipt))
                    # Only exact builtins and factory-issued guards prepare before
                    # model dispatch. Guard checks may perform authenticated GETs;
                    # unknown custom/wrapped providers retain legacy fencing.
                    prepared_request = (None if routed is not None else
                                        prepare_trusted_request(self.provider, request_messages, request_schemas))
                    if prepared_request is not None:
                        # Response validation and action schemas must describe the
                        # same request snapshot, not callback-mutated shared objects.
                        request_messages = copy.deepcopy(request_messages)
                        request_schemas = copy.deepcopy(request_schemas)
                    prepared_request_hash = (digest({'messages':request_messages,'schemas':request_schemas})
                                             if prepared_request is not None else None)
                    self.last_request = (request_messages, request_schemas)   # /btw continues it (btw.py)
                    if goal_context is not None:goal_context.reserve('provider',str(turn+1))
                    provider_action = self.journal.provider_prepare(self._owner,
                        prepared_request_hash if prepared_request_hash is not None else
                        digest({'messages':request_messages,'schemas':request_schemas,
                                **({'auto_route':routed.receipt} if routed is not None else {})}))
                    provider_start_payload={'turn':turn + 1}
                    if routed is not None:provider_start_payload['auto_route']=True
                    if goal_context is not None and goal_context.preview.repair_limit:
                        provider_start_payload.update(goal_context.dispatch_metadata())
                    self.journal.start(self._owner, provider_action, event=('provider_start', provider_start_payload))
                    self._notify('provider_start', provider_start_payload)
                    self._before_invoke()
                    if goal_context is not None:goal_context.check()
                    on_text = lambda chunk, owner=self._owner: self._text(chunk, owner)
                    on_text.on_thought = self._thought
                    import time as _time
                    asked_at = _time.monotonic()       # the request's wall time goes into the record: /statistic
                    try:
                        try:
                            if routed is not None:
                                response = routed.completion
                            elif prepared_request is None:
                                response = self.provider.complete(request_messages, request_schemas, on_text=on_text)
                            else:
                                response = complete_trusted_request(self.provider, prepared_request, on_text=on_text)
                        except BaseException:
                            self._flush_text(quiet=True)     # what streamed before the failure stays in the record
                            raise
                        self._flush_text()
                    except ProviderError as exc:
                        if ('truncated by max_output' in str(exc) and self._length_redos < 2 and routed is None
                                and not self.cancel_event.is_set()):
                            # 6.12 (OpenCode): an answer cut at the output limit is not the end of the turn — what came
                            # is kept, the model is told to go on in smaller pieces; twice at most, then the error.
                            self._length_redos += 1
                            message = {'role': 'assistant', 'content': (getattr(exc, 'partial', '') or '…')[-20000:]}
                            self._managed_guard()
                            self.journal.provider_complete(self._owner, provider_action, message,
                                                           {'turn': turn + 1, 'tool_count': 0, 'cut': True}, [])
                            messages.append(message)
                            note = {'role': 'user', 'content': '[unicore] Your last response hit the output token limit '
                                    '(stop reason: length). Do not apologize, recap, or repeat yourself. Continue from where '
                                    'you stopped and break the remaining work into smaller pieces (smaller tool calls, '
                                    'shorter files per call).'}
                            self._record('answer.cut', {'times': self._length_redos}, message=note)
                            messages.append(note)
                            self._notify('answer.cut', {'times': self._length_redos})
                            continue
                        self._provider_failed(provider_action, exc)
                        raise
                    if not extended:     # image tokens are not bytes: they would skew the calibration
                        self._calibrate(request_messages, request_schemas, getattr(response, 'usage', None), row['profile'])
                    self._cancelled()
                    try:
                        message, arguments = self._completion(response, used, request_schemas)
                    except _CallToRedo as redo:
                        # Nothing of this reply ran: its text stays, the model reads why and calls again (a turn).
                        self._redos = getattr(self, '_redos', 0) + 1
                        if self._redos > 6:
                            self._provider_failed(provider_action, AgentError(str(redo)))
                            raise AgentError('Provider requested an unknown or invalid tool: ' + str(redo)[:300]) from None
                        message = {'role': 'assistant', 'content': redo.content or '…'}
                        self._managed_guard()
                        self.journal.provider_complete(self._owner, provider_action, message,
                                                       {'turn': turn + 1, 'tool_count': 0, 'redo': True}, [])
                        messages.append(message)
                        note = {'role': 'user', 'content': '[unicore] Your tool call was not executed:\n- ' +
                                '\n- '.join(redo.problems) + '\nFix it and call again; do not apologize or recap.'}
                        self._record('tool_call.redo', {'problems': len(redo.problems)}, message=note)
                        messages.append(note)
                        self._notify('tool_call.redo', {'problems': list(redo.problems)})
                        continue
                    except AgentError as exc:
                        # The reply arrived but cannot be accepted: same unknown outcome as a failed request,
                        # with the reason kept for /recover and the interface's recovery card.
                        self._provider_failed(provider_action, exc)
                        raise AgentError(str(exc)) from ProviderError(str(exc))
                    calls = message.get('tool_calls', [])
                    thought = getattr(response, 'reasoning', '') or ''
                    if calls and thought:
                        self._turn_reasoning[calls[0]['id']] = thought
                    specs = []
                    for call, args in zip(calls, arguments):
                        name = call['function']['name']
                        schema = next((item for item in request_schemas if item['function']['name'] == name), None)
                        if schema is None:      # a deferred tool called by name: accepted, and sent in full from now on
                            schema = self._deferred_now[name]
                            mark = getattr(self.tools, 'mark_loaded', None)
                            if callable(mark):
                                mark((name,))
                        spec = tool_spec(self.tools, call['function']['name'], args, schema, self._owner.binding,
                                         custom_executor=self.tool_executor is not None)
                        spec['call_id'] = call['id']
                        specs.append(spec)
                    assistant_payload = {'turn':turn + 1,'tool_count':len(calls),'usage':getattr(response,'usage',{})}
                    if routed is None:
                        assistant_payload['seconds'] = round(_time.monotonic() - asked_at, 2)
                    self._managed_guard()
                    action_ids = self.journal.provider_complete(self._owner,provider_action,message,assistant_payload,specs)
                    self._notify('assistant', assistant_payload)
                    messages.append(message)
                    if not calls and goal_context is None and routed is None and self._redos < 3:
                        # 6.12 (review): an «answer» that is no answer — empty (all of it went into reasoning) or a tool
                        # call printed as text that the server did not parse — is not the end: one more step with a note
                        shown = message.get('content') or ''
                        problem = None
                        if not shown.strip():
                            problem = ('Your reply was empty (perhaps all of it went into reasoning). Write the answer '
                                       'to the person now, or call the tool you need.')
                        elif _PRINTED_CALL.search(shown):
                            problem = ('Your tool call came out as plain text (<tool_call>, <function=…>), so nothing ran. '
                                       'Call the tool with a real tool call, not as text.')
                        if problem:
                            self._redos += 1
                            note = {'role': 'user', 'content': '[unicore] ' + problem}
                            self._record('answer.redo', {'kind': 'empty' if not shown.strip() else 'printed_call'}, message=note)
                            messages.append(note)
                            self._notify('tool_call.redo', {'problems': [problem]})
                            continue
                    if not calls:
                        if goal_context is not None:
                            decision=goal_context.verify(remaining_turns=self.max_turns-turn-1)
                            if decision is not None:
                                from .goal_run import GoalVerificationDecision
                                if type(decision) is not GoalVerificationDecision or decision.kind not in ('complete','repair'):
                                    raise AgentError('Invalid goal verification decision')
                                goal_context.accept_decision(decision)
                                if decision.kind=='repair':
                                    # Feedback was atomically persisted with the owned repair reservation.
                                    # Continue this SAME attempt/lease; never call Agent.run again.
                                    messages.append({'role':'user','content':decision.feedback_message})
                                    goal_context.check()
                                    continue
                        self._record('completed', {}, status='completed')
                        if goal_context is not None:goal_context.complete()
                        return message['content']
                    for tool_call, args, action_id in zip(calls, arguments, action_ids):
                        self._cancelled()
                        identifier = tool_call['id']
                        function = tool_call['function']
                        intent = {'id':identifier,'name':function['name'],'arguments':copy.deepcopy(args)}
                        if goal_context is not None:goal_context.reserve('tool',action_id)
                        self.journal.start(self._owner, action_id, event=('tool_intent',intent))
                        self._notify('tool_intent', intent)
                        self._before_invoke()
                        if goal_context is not None:goal_context.check()
                        hold = getattr(self.tools, 'held', None)
                        held = hold(function['name']) if callable(hold) else None
                        if self.plan_mode:
                            from .plan_mode import refusal
                            planned = refusal(function['name'])
                            held = planned if planned is not None else held
                        if isinstance(held, str):
                            # The agent proposed the office and the person is being asked: nothing runs until
                            # they answer. Covers every execution path below, auto-edit included.
                            result = held
                        elif function['name'] == HISTORY_TOOL:
                            result = read_tool_history(messages, args)
                        elif function['name'] == CONTEXT_TOOL:
                            result = read_context_history(messages, args)
                        elif self.autonomy is not None or self._autonomy_original is not None:
                            from .autonomy import execute_autonomous
                            result = execute_autonomous(self,function['name'],args,action_id)
                            if result is None:
                                result = self.tools.execute(function['name'], args)
                        elif self.tool_executor is not None:
                            result = self.tool_executor(ToolExecutionContext(self.session_id, identifier), function['name'], args)
                        else:
                            result = self.tools.execute(function['name'], args)
                        if not isinstance(result, str) or len(result) > _MAX_CONTENT:
                            raise AgentError('Tool returned invalid or oversized output; outcome is uncertain')
                        # Execution and persistence cannot be atomic; on a crash in
                        # this gap resume closes the missing result as uncertain.
                        tool_message = {'role': 'tool', 'tool_call_id': identifier, 'content': result}
                        self._managed_guard()
                        tool_message = self.journal.complete(self._owner, action_id, result)
                        self._notify('tool_result', {'id':identifier,'name':function['name'],'result':result})
                        messages.append(tool_message)
                        if goal_context is not None:goal_context.tool_result(result)
                        self._cancelled()
                raise TurnLimitError('Alpha reached the maximum of {} model turns'.format(self.max_turns))
            except KeyboardInterrupt:
                self._record('cancelled', {}, status='cancelled')
                raise
            except TurnLimitError:
                self._record('limited', {}, status='limited')
                raise
            except PolicyStartError:
                policy_refused = not policy_guard_done
                raise
            except RecoveryRequired:
                raise
            except Exception as exc:
                if self.cancel_event.is_set():
                    self._record('cancelled', {}, status='cancelled')
                    raise KeyboardInterrupt() from exc
                self._record('failed', {'error':str(exc)}, status='failed')
                if isinstance(exc, AgentError):
                    raise
                raise AgentError('Alpha failed: {}'.format(exc)) from exc
            finally:
                if model_router is not None:
                    model_router.end(self.provider)
                discard_trusted_request(prepared_request)
                if goal_context is not None:goal_context.close()
                try:
                    self._managed_guard()
                    replacement = self.store._attempt_owners.get(lease.nonce) if policy_refused else None
                    if (replacement is not None and replacement is not self._owner and
                            replacement.lease is lease and replacement.session_id == self.session_id and
                            replacement.generation > self._owner.generation):
                        # A pre-dispatch validation callback fenced this exact owner.
                        # Verify the replacement; never close or reclaim its attempt.
                        # I/O/schema/boundary failures still propagate normally.
                        assert_owner(self.store, replacement)
                    else:
                        self.journal.close(self._owner)
                finally:
                    self._owner = None
                    self._goal_snapshot = None
