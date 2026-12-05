"""Bounded child agents with durable membership and explicit patch integration.

Permissions here are application policy, not an operating-system sandbox.
Worktrees and evidence are deliberately retained after failure or cancellation.
"""
from . import platform_compat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import hashlib
import json
import copy
import os
import stat
import re
from pathlib import Path
import subprocess
import tempfile
import threading
import uuid


CHILD_NOTE = ('[Note from [unicore], not written by the person. You work in a private copy of the project. Your tools '
              'take paths relative to its root, for example "demo/file.txt"; "." is the project root. The copy stands '
              'for the whole project: create and change files here. Do not use absolute paths and do not try to reach '
              'the original project folder: your changes are reviewed and transferred to it afterwards.]')



CHILD_TURNS = 40          # model requests one executor may make (was 20: real tasks on a local model ran out)
WRAP_UP = ('Лимит шагов исчерпан ({} запросов к модели). Инструменты больше не доступны. Кратко и по делу: '
           'что ты успел сделать и выяснить, какие файлы изменил, и что осталось сделать. Без вступлений.')


def child_turns():
    """Steps of one executor: CHILD_TURNS, or UNICORE_CHILD_TURNS (5..200) when the person set it."""
    try:
        value = int(os.environ.get('UNICORE_CHILD_TURNS', ''))
    except ValueError:
        return CHILD_TURNS
    return value if 5 <= value <= 200 else CHILD_TURNS


class _NoTools:
    """The tool set of the wrap-up request after the step limit: none."""

    def schemas(self):
        return []

    def execute(self, name, arguments):
        raise RuntimeError('No tools after the step limit')

class UltraError(Exception):
    pass


class UltraCoordinator:
    # Optional external terminal executors (claude_terminal.ClaudeOffice), attached by the caller before register().
    terminal_executors = None
    # Optional per-role model chooser of the same endpoint (model_router.ModelRouter.child_profile); None = profile.
    child_profile = None

    def __init__(self, root, profile, store, parent_session_id, *, allow_write=False,
                 allow_command=False, approve=None, artifacts=None, cancel_event=None,
                 max_agents=3, provider_factory=None, helper_profiles=None, office_binding=None, on_event=None, initial_helper_profiles=None, verification_spec=None,
                 turn_budget=None):
        if type(max_agents) is not int or not 1 <= max_agents <= 16:
            raise ValueError('max_agents must be an integer between 1 and 16')
        if type(profile.slots) is not int or profile.slots < 1:
            raise ValueError('profile.slots must be positive')
        self.root = Path(root).resolve()
        self.profile = profile
        self.store = store
        self.parent_id = self._identifier(parent_session_id)
        self.allow_write = allow_write
        self.allow_command = allow_command
        self.approve = approve
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.max_agents = max_agents
        # (children, rounds) the main agent may start within one of its turns; None = unbounded (legacy callers).
        if turn_budget is not None and (not isinstance(turn_budget, tuple) or len(turn_budget) != 2 or
                any(type(value) is not int or not 1 <= value <= 256 for value in turn_budget)):
            raise ValueError('turn_budget must be (children, rounds), each 1..256')
        self.turn_budget = turn_budget
        self._turn_usage = {}
        self.provider_factory = provider_factory
        self.helper_profiles = helper_profiles
        self.office_binding = office_binding
        self.on_event = on_event
        from .verification import VerificationSpec,runtime_identity
        self._verification_validator=runtime_identity
        if verification_spec is not None and type(verification_spec) is not VerificationSpec:
            raise ValueError('Expected an immutable caller VerificationSpec')
        self.verification_spec = verification_spec
        self._verification_identity = verification_spec.identity() if verification_spec else None
        self._verification_lock = threading.Lock()
        self._helper_semaphores = {}
        self.semaphore = threading.BoundedSemaphore(profile.slots)
        # Children start one at a time (worktree, snapshot copy, session row); only their work runs in parallel.
        # Three `git worktree add` at once lost one child on Windows now and then (CI, 25.11: 2 of 3 integrated).
        self._setup_lock = threading.Lock()
        self._delegate_lock = threading.Lock()
        self._routing_lock = threading.Lock()
        self._preferred_route = None
        self._route_rows = []
        self._observed_children = {}
        self._children_trimmed = False
        self._cache_routes(initial_helper_profiles if helper_profiles is not None else None)
        # Stable across coordinator recreation when callers supply their state directory.
        self.artifacts = Path(artifacts).resolve() if artifacts is not None else (
            Path(store.path).resolve().parent / 'artifacts')
        if self.artifacts == self.root or self.root in self.artifacts.parents:
            raise ValueError('Ultra artifacts must be outside the project')
        self.runtime = self.artifacts / 'ultra' / self.parent_id
        from .managed_workspace import scope_for
        self._managed_layout=scope_for(self.root)
        if self._managed_layout is not None:
            self._managed_layout.contains(self.artifacts)
            self._managed_layout.contains(Path(store.path).resolve())
            if self.root!=self._managed_layout.project or Path(store.path).resolve()!=self._managed_layout.state/'sessions.sqlite3':
                raise UltraError('Managed coordinator project or state differs from its fixed scope')

    def _cache_routes(self, profiles):
        from .config import ModelProfile
        office = self.helper_profiles is not None
        if office and profiles is None:
            rows = []
        else:
            if office and (not isinstance(profiles, dict) or len(profiles) > 16):
                raise UltraError('Invalid routing snapshot')
            rows = []
            for route, profile in (profiles.items() if office else [(None, self.profile)]):
                if not isinstance(profile, ModelProfile):
                    raise UltraError('Invalid routing profile')
                if office and (not isinstance(route, str) or not route or len(route) > 128 or
                               route == 'main' or any(not (c.isascii() and (c.isalnum() or c in '-_:')) for c in route) or
                               profile.model != route):
                    raise UltraError('Invalid helper routing snapshot')
                rows.append({'route': route, 'requested_model': profile.model,
                             'context_window': profile.context_window, 'max_output': profile.max_output,
                             'slots': profile.slots, 'availability': 'configured_not_verified',
                             'model_identity': 'route_alias_not_verified' if office else 'configured_model_not_verified'})
        with self._routing_lock:
            self._route_rows = rows

    def routing_view(self):
        """Cached metadata only: no files, callbacks, provider probes or durable preferences."""
        with self._routing_lock:
            preferred = self._preferred_route
            view = copy.deepcopy({'schema_version': 1,
                'source': 'host_office' if self.helper_profiles is not None else 'single_profile',
                'snapshot': 'cached_configuration_not_live',
                'preferred_helper_route': preferred,
                'preference_status': ('none' if preferred is None else
                    'configured' if any(r['route'] == preferred for r in self._route_rows) else 'stale'),
                'routes': self._route_rows, 'children': list(self._observed_children.values()),
                'children_trimmed': self._children_trimmed})
        executors = self._terminal_rows()
        if executors:
            view['executors'] = executors
        return view

    def _terminal_rows(self):
        # Listed only when the person turned the executor on and its preflight passed (cached, no probe).
        office = self.terminal_executors
        if office is None or self.helper_profiles is not None or self._managed_layout is not None:
            return []
        return office.rows_view()

    def _terminal_tasks(self, tasks):
        """Per-task executor choice. Removes the 'executor' key before the usual task validation and returns
        {id(task): Agent-compatible runner} for the tasks that chose an external terminal executor."""
        chosen = {}
        for task in tasks if isinstance(tasks, list) else ():
            if not isinstance(task, dict) or 'executor' not in task:
                continue
            value = task.pop('executor')
            if value != 'claude-code':
                raise UltraError('executor must be "claude-code" or omitted; nothing started')
            if not self._terminal_rows():
                raise UltraError('The claude-code executor is not available in this session (the person turns it on with '
                                 '/office claude on; ultra mode only, not Office routes or managed copies); nothing started')
            problem = self.terminal_executors.check()
            if problem:
                raise UltraError('Claude Code preflight failed: ' + problem + ' Nothing started.')
            chosen[id(task)] = self.terminal_executors.task()
        return chosen

    def set_preferred_route(self, route):
        """Explicit session constraint, not ranking; dispatch revalidates current allowlist."""
        if not self._delegate_lock.acquire(False):
            raise UltraError('Cannot change routing constraint during dispatch')
        try:
            if route is not None and self.helper_profiles is None:
                raise UltraError('Helper routing constraints require Office')
            with self._routing_lock:
                if route is not None and (not isinstance(route, str) or
                        not any(row['route'] == route for row in self._route_rows)):
                    raise UltraError('Helper route is not in the cached allowlist')
                self._preferred_route = route
        finally:
            self._delegate_lock.release()

    def _routing_receipt(self, kind, payload):
        ident = payload.get('session_id')
        if not ident:
            return
        with self._routing_lock:
            if kind == 'ultra.child_created':
                if len(self._observed_children) >= 128:
                    del self._observed_children[next(iter(self._observed_children))]
                    self._children_trimmed = True
                self._observed_children[ident] = {'session_id': ident, 'status': 'created',
                    'routing': copy.deepcopy(payload.get('routing')), 'verification': 'not_verified',
                    'role': payload.get('role', 'implement'), 'lane': payload.get('lane', '')}
            elif ident in self._observed_children:
                if kind == 'ultra.child_result':
                    self._observed_children[ident]['status'] = payload.get('status', 'unknown')
                    if 'verdict' in payload:
                        self._observed_children[ident]['verdict'] = payload['verdict']
                elif kind == 'ultra.child_event' and payload.get('kind') in (
                        'running', 'completed', 'failed', 'cancelled', 'limited', 'interrupted'):
                    self._observed_children[ident]['status'] = payload['kind']

    def _notify(self, kind, payload):
        # Observers must never change execution or durable outcomes.
        if self.on_event is not None:
            try:
                self.on_event(kind, copy.deepcopy(payload))
            except Exception:
                pass
        self._managed_guard()

    def _managed_guard(self):
        if self._managed_layout is not None:self._managed_layout.validate()

    def _event(self, kind, payload):
        self._managed_guard()
        self.store.event(self.parent_id, kind, payload)
        self._routing_receipt(kind, payload)
        self._notify(kind, payload)

    def _child_event(self, session_id, kind, payload):
        # Child text/tool arguments can be large or sensitive; only lifecycle metadata.
        if kind not in ('running', 'provider_start', 'tool_intent', 'tool_result',
                        'completed', 'failed', 'cancelled', 'limited'):
            return
        event = {'session_id': session_id, 'kind': kind}
        if kind in ('tool_intent', 'tool_result'):
            event['name'] = payload.get('name', '')
        self._routing_receipt('ultra.child_event', event)
        self._notify('ultra.child_event', event)

    @staticmethod
    def _identifier(value):
        if not isinstance(value, str) or not value or len(value) > 128:
            raise UltraError('Invalid session identifier')
        if any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in value):
            raise UltraError('Invalid session identifier')
        return value

    def _routing_status(self, args):
        if not isinstance(args, dict) or args:
            raise UltraError('routing_status takes no arguments')
        view = self.routing_view()
        view['turn_budget'] = self._budget_view()
        return view

    def _turn_generation(self):
        # The parent's current attempt: every main-agent turn is one attempt (attempts.py).
        try:
            row = self.store._db.execute('SELECT coalesce(max(generation),0) FROM v2_attempts WHERE session_id=?',
                                         (self.parent_id,)).fetchone()
            return int(row[0])
        except Exception:
            return 0

    def _budget_view(self):
        children, rounds = self._turn_usage.get(self._turn_generation(), (0, 0))
        limit = self.turn_budget or (None, None)
        return {'scope': 'current_main_agent_turn', 'children_per_turn': limit[0], 'rounds_per_turn': limit[1],
                'children_used': children, 'rounds_used': rounds,
                'children_left': None if limit[0] is None else max(0, limit[0] - children),
                'rounds_left': None if limit[1] is None else max(0, limit[1] - rounds)}

    def _spend_budget(self, count):
        if self.turn_budget is None:
            return
        generation = self._turn_generation()
        children, rounds = self._turn_usage.get(generation, (0, 0))
        if rounds + 1 > self.turn_budget[1] or children + count > self.turn_budget[0]:
            raise UltraError('Turn delegation budget spent (children %d/%d, rounds %d/%d); nothing started. '
                             'Stop delegating and finish this task yourself.' % (
                                 children, self.turn_budget[0], rounds, self.turn_budget[1]))
        self._turn_usage = {generation: (children + count, rounds + 1)}

    def register(self, executor):
        executor.add_tool({'type': 'function', 'function': {
            'name': 'routing_status',
            'description': 'Read cached configured routes and the explicit user session constraint before delegation. No live probe, model identity proof or quality ranking; completed does not mean verified.',
            'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}},
            lambda args: self._response(self._routing_status, args))
        properties = {'goal': {'type': 'string'}, 'acceptance_criteria': {
            'type': 'array', 'minItems': 1, 'maxItems': 16,
            'items': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
            'description': 'Optional explicit success criteria. Requires inspect_child before integration; inspection is not proof tests passed.'},
            'role': {'type': 'string', 'enum': ['explore', 'implement', 'verify'],
                     'description': 'explore: read-only investigation, findings with file:line evidence, no patch. '
                                    'implement (default): changes files in its copy, returns a patch. '
                                    'verify: read-only independent review against acceptance criteria, ends with VERDICT: PASS or FAIL, no patch.'},
            'review': {'type': 'string', 'description': 'verify only: session_id of a completed implement child whose patch is reviewed. Omit to review the current project.'},
            'lane': {'type': 'string', 'minLength': 1, 'maxLength': 60, 'description': 'Short lane name shown to the person, e.g. "src/api".'}}
        required = ['goal']
        description = ('Run bounded child goals in isolated worktrees; returns actual sessions and patches. Does not integrate changes. '
                       'Each child works in its own copy of the project: write paths in goals relative to the project root, never absolute. '
                       'If a child could not do its part because of how the goal was written, correct the goal and delegate again before doing that part yourself. '
                       'Children of one call run in parallel. Explore and verify children are read-only, return findings or a verdict and no patch, and cannot be integrated. '
                       'routing_status shows the per-turn budget.')
        if self.helper_profiles is not None:
            properties['model'] = {'type': 'string', 'description': 'Explicit helper route from office_status, never main or expert.'}
            required.append('model')
            description += (' Read routing_status before dispatch: an explicit user session constraint may limit the route; mismatches or removed routes fail without fallback. Office mode: each task still requires model equal to a current helper route from office_status. '
                            'No fallback to main or experts. Experts only advise through ask_expert. '
                            'Child changes still require explicit integrate_child.')
        if self.terminal_executors is not None and self.helper_profiles is None:
            properties['executor'] = self.terminal_executors.schema()
        executor.add_tool({
            'type': 'function', 'function': {
                'name': 'delegate_tasks',
                'description': description,
                'parameters': {'type': 'object', 'properties': {'tasks': {
                    'type': 'array', 'minItems': 1, 'maxItems': self.max_agents,
                    'items': {'type': 'object', 'properties': properties,
                              'required': required, 'additionalProperties': False}}},
                    'required': ['tasks'], 'additionalProperties': False}}},
            lambda args: self._response(self._delegate, args))
        executor.add_tool({
            'type': 'function', 'function': {
                'name': 'inspect_child',
                'description': 'Read current child patch, criteria and summary before integration. Returns bounded untrusted evidence, not independent verification or test success.',
                'parameters': {'type': 'object', 'properties': {'session_id': {'type': 'string'}},
                               'required': ['session_id'], 'additionalProperties': False}}},
            lambda args: self._response(self._inspect, args))
        executor.add_tool({'type':'function','function':{
            'name':'verify_child',
            'description':'Execute the caller-pinned check on a disposable completed-child snapshot with command permission. Observed check exit is not correctness or combined-parent verification. No model-provided check.',
            'parameters':{'type':'object','properties':{'session_id':{'type':'string'}},
                          'required':['session_id'],'additionalProperties':False}}},
            lambda args:self._response(self._verify,args))
        executor.add_tool({
            'type': 'function', 'function': {
                'name': 'integrate_child',
                'description': 'Apply the child patch to the unchanged parent baseline with write permission. Stop on conflicts or unsupported metadata.',
                'parameters': {'type': 'object', 'properties': {'session_id': {'type': 'string'}},
                               'required': ['session_id'], 'additionalProperties': False}}},
            lambda args: self._response(self._integrate, args))

    @staticmethod
    def _response(handler, args):
        try:
            result = handler(args)
            return json.dumps(dict(ok=True, **result))
        except Exception as exc:
            return json.dumps({'ok': False, 'error': {'code': 'ultra_error', 'message': str(exc)}})

    def _check_cancelled(self):
        self._managed_guard()
        if self.cancel_event.is_set():
            raise UltraError('Ultra cancelled; no new dispatch or integration permitted')

    @staticmethod
    def _git(root, *args, allowed=(0,), umask=-1):
        from .managed_workspace import validate_git_paths,temporary_root,trusted_git
        managed=validate_git_paths(root);temporary=temporary_root(root)
        names = ('PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'TMP', 'TEMP', 'LANG',
                 'LC_ALL', 'LC_CTYPE', 'SYSTEMROOT', 'SystemRoot', 'WINDIR', 'PATHEXT')
        if platform_compat.IS_WINDOWS:
            # Git for Windows needs USERPROFILE/HOMEDRIVE (identity for worktree commits), APPDATA, COMSPEC…
            environment = platform_compat.child_environment()
        else:
            environment = {name: os.environ[name] for name in names if name in os.environ}
        environment['GIT_TERMINAL_PROMPT'] = '0'
        environment['GIT_OPTIONAL_LOCKS'] = '0'
        if managed is not None:
            environment.update(GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,GIT_ATTR_NOSYSTEM='1')
        if temporary is not None:environment.update(PATH='/usr/bin:/bin',TMPDIR=temporary,TMP=temporary,TEMP=temporary)
        command = [trusted_git() if temporary is not None else 'git', '--no-pager', '-c', 'core.hooksPath=' + os.devnull,
                   '-c', 'core.fsmonitor=false', '-c', 'core.longpaths=true', '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false', '-C', str(root)]

        def run(arguments, permitted):
            with tempfile.TemporaryFile(dir=temporary) as output, tempfile.TemporaryFile(dir=temporary) as errors:
                result = subprocess.run(command + list(arguments), stdout=output, stderr=errors,
                                        timeout=30, env=environment, umask=umask)
                if result.returncode not in permitted:
                    errors.seek(0)
                    message = errors.read(4000).decode('utf-8', errors='replace').strip()
                    raise UltraError('Git operation failed: ' + message)
                output.seek(0)
                data = output.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise UltraError('Git evidence exceeds the 16 MiB safety bound')
                return data

        # Checkout/status/diff can otherwise run arbitrary configured filters even
        # when no command permission was granted. Read names only, never values.
        keys = run(('config', '--null', '--name-only', '--get-regexp',
                    r'^filter\..*\.(clean|smudge|process|required)$'), (0, 1))
        filters = {os.fsdecode(key).rsplit('.', 1)[0] for key in keys.split(b'\0') if key}
        for prefix in sorted(filters):
            for suffix, value in (('clean', ''), ('smudge', ''), ('process', ''), ('required', 'false')):
                command += ['-c', prefix + '.' + suffix + '=' + value]
        return run(args, allowed)

    def _clean_head(self):
        top = Path(self._git(self.root, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
        if top != self.root and not platform_compat.same_place(top, self.root):
            raise UltraError('Ultra project must be the Git worktree root (project: ' + str(self.root)
                             + '; git root: ' + str(top) + ')')
        if self._git(self.root, 'status', '--porcelain', '--untracked-files=all'):
            raise UltraError('Ultra requires a clean parent worktree, including untracked files')
        return self._git(self.root, 'rev-parse', 'HEAD').decode().strip()

    def _validate_parent(self):
        self._managed_guard()
        parent = self.store.load(self.parent_id)
        if self._managed_layout is not None:
            from .managed_workspace import bind_managed_session
            bind_managed_session(self.store,self.parent_id,self._managed_layout,resumed=True)
        if Path(parent['root']).resolve() != self.root:
            raise UltraError('Parent session belongs to a different project')

    def _delegate(self, args):
        # Own nested task contracts before validation, callbacks, or worker dispatch.
        # Caller-held lists must not change prompts after durable membership is saved.
        args = copy.deepcopy(args)
        if not isinstance(args, dict) or set(args) != {'tasks'}:
            raise UltraError('Expected only tasks')
        tasks = args['tasks']
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= self.max_agents:
            raise UltraError('tasks must contain 1..%s goals' % self.max_agents)
        executors = self._terminal_tasks(tasks)

        for task in tasks:
            required_keys = {'goal', 'model'} if self.helper_profiles is not None else {'goal'}
            if (not isinstance(task, dict) or not required_keys <= set(task) or
                    not set(task) <= required_keys | {'acceptance_criteria', 'role', 'review', 'lane'} or
                    not isinstance(task['goal'], str) or not task['goal'].strip() or len(task['goal']) > 100000):
                raise UltraError('Each task requires a nonempty bounded goal and, in Office, an explicit helper model')
            if 'acceptance_criteria' in task:
                criteria = task['acceptance_criteria']
                if (not isinstance(criteria, list) or not 1 <= len(criteria) <= 16 or
                        any(not isinstance(item, str) or not item.strip() or len(item) > 2000 for item in criteria)):
                    raise UltraError('acceptance_criteria must contain 1..16 nonempty bounded strings')
            from .ultra_workflow import ROLES
            if task.get('role', 'implement') not in ROLES:
                raise UltraError('role must be explore, implement or verify')
            if 'review' in task and (task.get('role') != 'verify' or not isinstance(task['review'], str)):
                raise UltraError('review names the implement child a verify task reviews; only role verify takes it')
            if 'lane' in task and (not isinstance(task['lane'], str) or not task['lane'].strip() or len(task['lane']) > 60):
                raise UltraError('lane must be a short nonempty name (up to 60 characters)')
        self._check_cancelled()
        # A coordinator may service more than one tool caller; cap total worker lifetime too.
        with self._delegate_lock:
            self._check_cancelled()
            self._validate_parent()
            reviews = {}
            for task in tasks:
                if 'review' in task:
                    ident = self._identifier(task['review'])
                    membership, worktree = self._membership(ident)
                    if membership.get('role', 'implement') != 'implement':
                        raise UltraError('Only the patch of a completed implement child can be reviewed')
                    reviews[ident] = (ident, membership, worktree)
            self._spend_budget(len(tasks))
            # Reload the allowlist at dispatch, not when the original session started.
            profiles = self.helper_profiles() if self.helper_profiles is not None else None
            if self.helper_profiles is not None and profiles is None:
                raise UltraError('Office routing configuration unavailable; no fallback was used')
            self._cache_routes(profiles)
            with self._routing_lock:
                preferred = self._preferred_route
            if preferred is not None and (profiles is None or preferred not in profiles):
                raise UltraError('Preferred helper route ' + preferred + ' is stale; no fallback was used')
            selected = []
            for task in tasks:
                if profiles is None:
                    selected.append((self._local_profile(task), self.semaphore, None))
                    continue
                route = task.get('model')
                if not isinstance(route, str) or route not in profiles:
                    raise UltraError('Office helper route is not currently allowed; no fallback was used')
                if preferred is not None and route != preferred:
                    raise UltraError('Task conflicts with user session routing constraint ' + preferred + '; no fallback was used')
                profile = profiles[route]
                key = tuple(sorted(asdict(profile).items()))
                semaphore = self._helper_semaphores.setdefault(key, threading.BoundedSemaphore(profile.slots))
                selected.append((profile, semaphore, route))
            snapshot = head = None
            # Read-only children never integrate, so they never open a new integration batch (snapshot marker).
            writes = any(task.get('role', 'implement') == 'implement' for task in tasks)
            needs_base = any('review' not in task for task in tasks)
            needs_snapshot = needs_base and self._managed_layout is not None
            if needs_base and not needs_snapshot:
                try:
                    head = self._clean_head()
                except UltraError as exc:
                    if str(exc) != 'Ultra requires a clean parent worktree, including untracked files':
                        raise
                    needs_snapshot=True
            if needs_snapshot:
                from .working_snapshot import WorkingSnapshot
                snapshot = WorkingSnapshot.create(self.root,self.runtime)
                head = snapshot.baseline['state']['head']
                if self.helper_profiles is not None:
                    refreshed = self.helper_profiles()
                    if refreshed is None or any(route not in refreshed or refreshed[route] != profile
                                                for profile, semaphore, route in selected):
                        raise UltraError('Office routes changed during snapshot preparation; no fallback was used')
                    self._cache_routes(refreshed)
                snapshot.validate()
                if writes:
                    self._event('ultra.snapshot_created', {'snapshot_id':snapshot.snapshot_id,
                        'files':snapshot.baseline['files'],'total_bytes':snapshot.baseline['total_bytes'],
                        'history_included':False})
                self._check_cancelled()
                snapshot.validate()
                if self.helper_profiles is not None:
                    refreshed = self.helper_profiles()
                    if refreshed is None or any(route not in refreshed or refreshed[route] != profile
                                                for profile, semaphore, route in selected):
                        raise UltraError('Office routes changed during snapshot preparation; no fallback was used')
            self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
            with ThreadPoolExecutor(max_workers=self.max_agents, thread_name_prefix='unicore-child') as pool:
                futures = []
                try:
                    for task, (profile, semaphore, route) in zip(tasks, selected):
                        extra = {'snapshot':snapshot} if snapshot is not None and 'review' not in task else {}
                        if task.get('role', 'implement') != 'implement' or 'lane' in task:
                            extra.update(role=task.get('role', 'implement'), lane=task.get('lane'),
                                         review=reviews.get(task.get('review')))
                        if id(task) in executors:
                            extra['executor'] = executors[id(task)]
                        futures.append(pool.submit(self._child, task['goal'], head, profile, semaphore, route, task.get('acceptance_criteria'), self._routing_metadata(profile, route, preferred), **extra))
                    children = [future.result() for future in futures]
                except KeyboardInterrupt:
                    # Signal active children before the pool context waits for them.
                    # Otherwise CLI-level cancellation cannot run until they finish.
                    self.cancel_event.set()
                    for future in futures:
                        future.cancel()
                    raise
        return {'children': children}

    def _local_profile(self, task):
        """Without Office: the main profile, or the per-role model of the same endpoint (model_router.py)."""
        chooser = self.child_profile
        if chooser is None:
            return self.profile
        try:
            chosen = chooser(task.get('role', 'implement'))
        except Exception:
            return self.profile
        from .config import ModelProfile
        if (type(chosen) is not ModelProfile or chosen.base_url != self.profile.base_url or
                chosen.api_key_env != self.profile.api_key_env):
            return self.profile
        return chosen

    def _routing_metadata(self, profile, route, preferred=None):
        office = self.helper_profiles is not None
        return {'source': 'host_office' if office else 'single_profile', 'role': 'helper',
                'route': route, 'requested_model': profile.model,
                'selection_reason': 'user_session_constraint' if preferred is not None else
                    'explicit_task' if office else 'inherited_profile',
                'model_identity': 'route_alias_not_verified' if office else 'configured_model_not_verified'}

    def _child_prompt(self, goal, acceptance_criteria=None):
        """The executor's first message: the goal as written for its private copy of the project.

        The main agent sometimes writes the project's own absolute path into a goal. An executor cannot reach
        that folder and must not: its tools work inside its copy. So that path is rewritten to the same place
        in the copy, and a labelled note says where the executor works. The stored goal stays as delegated,
        and a goal without that path is passed on unchanged.
        """
        root = re.escape(str(self.root))

        def local(text):
            text = re.sub(root + r'/+(?=[\w.@~+-])', '', text)                          # <project>/demo/a.txt -> demo/a.txt
            return re.sub(root + r'/*(?![\w-]|\.\w)', 'the project root', text)        # <project> alone

        prompt = local(goal)
        rewritten = prompt != goal or any(local(item) != item for item in acceptance_criteria or ())
        if acceptance_criteria:
            prompt += '\n\nAcceptance criteria (report evidence and unmet criteria honestly):\n' + '\n'.join(
                '- ' + local(criterion) for criterion in acceptance_criteria)
        return prompt + '\n\n' + CHILD_NOTE if rewritten else prompt

    def _review_checkout(self, review, directory, worktree):
        """A verifier's private copy: the reviewed child's base with exactly its current patch applied."""
        ident, membership, source = review
        base = membership.get('child_base_commit', membership['parent_head'])
        patch = self._write_patch(source, base, directory / 'reviewed.patch')
        paths = self._changed_paths(source, base)
        self._git(source, 'worktree', 'add', '--detach', str(worktree), base)
        if patch:
            self._git(worktree, 'apply', '--binary', str(directory / 'reviewed.patch'))
        return {'session_id': ident, 'sha256': hashlib.sha256(patch).hexdigest(), 'paths': paths[:200],
                'goal': membership.get('goal', ''), 'acceptance_criteria': membership.get('acceptance_criteria'),
                'parent_head': membership['parent_head'], 'base': base}

    def _child(self, goal, head, profile=None, semaphore=None, route=None, acceptance_criteria=None, routing=None, snapshot=None,
               role='implement', lane=None, review=None, executor=None):
        from .engine import Agent, TurnLimitError
        from .ultra_workflow import READ_ONLY, ReadOnlyTools, role_prompt, verdict
        from .provider import ChatCompletionsProvider
        from .tools import ToolExecutor
        profile = self.profile if profile is None else profile
        semaphore = self.semaphore if semaphore is None else semaphore
        routing = copy.deepcopy(routing if routing is not None else self._routing_metadata(profile, route))
        if executor is not None:
            routing.update(executor=executor.name, requested_model=executor.name, selection_reason='explicit_task',
                           model_identity='own_login_not_verified')
        token = uuid.uuid4().hex
        directory = self.runtime / token
        worktree = directory / 'worktree'
        child_head = snapshot.commit if snapshot is not None else head
        session_id = None
        error = None
        summary = ''
        reviewed = None
        try:
            self._check_cancelled()
            directory.mkdir(mode=0o700)
            with self._setup_lock:
                if review is not None:
                    reviewed = self._review_checkout(review, directory, worktree)
                    head, child_head = reviewed['parent_head'], reviewed['base']
                    acceptance_criteria = acceptance_criteria or reviewed['acceptance_criteria']
                elif snapshot is None:
                    self._git(self.root, 'worktree', 'add', '--detach', str(worktree), head)
                else:
                    snapshot.add_child(worktree)
                session_id = self.store.create(worktree, asdict(profile), agent='Alpha child', parent_id=self.parent_id)
            if self.office_binding is not None:
                from .office import write_binding
                write_binding(Path(self.store.path).parent / 'artifacts' / session_id / 'office.json', self.office_binding)
            membership = {'session_id': session_id, 'token': token, 'parent_head': head, 'goal': goal,
                          'acceptance_criteria': acceptance_criteria, 'routing': copy.deepcopy(routing)}
            if role != 'implement' or lane:
                membership.update(role=role, lane=' '.join(str(lane or '').split())[:60])
            if reviewed is not None:
                membership.update(review=reviewed['session_id'], review_sha256=reviewed['sha256'])
            if snapshot is not None:
                membership.update(base_kind='working_snapshot', snapshot_schema=1,
                    snapshot_id=snapshot.snapshot_id, child_base_commit=child_head,
                    snapshot_fingerprint=snapshot.baseline['fingerprint'])
                if self._managed_layout is not None:
                    membership['managed_scope']={'namespace_id':self._managed_layout.namespace_id,'registry_sha256':self._managed_layout.registry_sha256,'scope':'managed_copy_only'}
            if self._verification_identity is not None:
                membership['verification_contract'] = copy.deepcopy(self._verification_identity)
            self._event('ultra.child_created', membership)
            self._check_cancelled()
            if executor is not None:
                # Agent-compatible: executor(provider, tools, store, session_id, ...).run(goal) drives the
                # external program in this worktree; the provider is never called.
                Agent = executor
            provider = (self.provider_factory or ChatCompletionsProvider)(
                profile, cancel_event=self.cancel_event, semaphore=semaphore)
            try:
                provider.follow_settings = True      # executors take the person's /settings limits too
            except AttributeError:
                pass
            commands = role == 'verify' and self.allow_command is True
            if role in READ_ONLY:
                # Enforced by the tools, whatever the session allows: no write tools, no approval prompts.
                tools = ReadOnlyTools(worktree, commands=commands, role=role, artifacts=directory / 'commands',
                                      cancel_event=self.cancel_event)
            else:
                tools = ToolExecutor(worktree, allow_write=self.allow_write,
                                     allow_command=self.allow_command, approve=self.approve,
                                     artifacts=directory / 'commands', cancel_event=self.cancel_event)
                tools.permission_rules = getattr(self, 'permission_rules', None)
            tools.ask_person = getattr(self, 'ask_person', None)        # ask_user from a helper reaches the person
            child_goal = role_prompt(role, self._child_prompt(goal, acceptance_criteria), commands=commands, review=reviewed)
            turns = child_turns()
            try:
                summary = Agent(provider, tools, self.store, session_id, max_turns=turns,
                                cancel_event=self.cancel_event,
                                on_event=lambda kind, payload: self._child_event(session_id, kind, payload)).run(child_goal)
            except TurnLimitError:
                if executor is not None or self.cancel_event.is_set():
                    raise
                # 27.11: an executor that ran out of steps came back «лимит» with nothing at all — the main agent
                # lost everything it had found. One more request, without tools, asks it for what it has.
                summary = self._wrap_up(Agent, provider, session_id, turns)
                if not summary:
                    raise
        except (Exception, KeyboardInterrupt) as exc:
            error = str(exc) or type(exc).__name__
            if session_id is not None:
                current = self.store.load(session_id)['status']
                # Agent owns ordinary terminal states; setup failures still need truthful state.
                if current not in ('completed', 'failed', 'cancelled', 'interrupted', 'limited'):
                    self.store.status(session_id, 'cancelled' if self.cancel_event.is_set() else 'failed')
        status = self.store.load(session_id)['status'] if session_id else (
            'cancelled' if self.cancel_event.is_set() else 'failed')
        patch_path = None
        if worktree.is_dir() and role not in READ_ONLY:
            try:
                patch_path = str(directory / 'changes.patch')
                self._write_patch(worktree, child_head, Path(patch_path))
            except Exception as exc:
                error = (error + '; ' if error else '') + 'Patch artifact failed: ' + str(exc)
                patch_path = None
        result = {'session_id': session_id, 'goal': goal, 'status': status,
                  'worktree': str(worktree), 'patch': patch_path, 'summary': summary, 'routing': copy.deepcopy(routing)}
        if route is not None:
            result['model'] = route
        if role != 'implement' or lane:
            result.update(role=role, lane=' '.join(str(lane or '').split())[:60])
        if role == 'verify':
            result['verdict'] = verdict(summary) if status == 'completed' else 'none'
            if reviewed is not None:
                result.update(review=reviewed['session_id'], review_sha256=reviewed['sha256'])
        if error is not None:
            result['error'] = error
        if executor is not None:
            result['executor'] = executor.report()
        self._event('ultra.child_result', result)
        return result

    def _wrap_up(self, Agent, provider, session_id, turns):
        """After the step limit: the executor's own account of what it did and found (no tools); '' if none.
        The session keeps its «limited» status — the summary is partial work, not a finished task."""
        try:
            text = Agent(provider, _NoTools(), self.store, session_id, max_turns=1, cancel_event=self.cancel_event,
                         on_event=lambda kind, payload: self._child_event(session_id, kind, payload)).run(WRAP_UP.format(turns))
        except Exception:      # noqa: BLE001 - the limit stays the answer
            text = ''
        try:
            self.store.status(session_id, 'limited')
        except Exception:      # noqa: BLE001
            pass
        text = str(text or '').strip()
        return ('[Лимит шагов: задача не доведена до конца. Что успел исполнитель:]\n' + text) if text else ''

    def _write_patch(self, worktree, head, destination):
        if self._git(worktree, 'rev-parse', 'HEAD').decode().strip() != head:
            raise UltraError('Child HEAD changed; refusing an ambiguous patch')
        self._changed_paths(worktree, head)
        patch = self._git(worktree, 'diff', '--binary', '--no-ext-diff', '--no-textconv', head, '--')
        untracked = self._git(worktree, 'ls-files', '--others', '-z')
        for raw in untracked.split(b'\0'):
            if raw:
                path = os.fsdecode(raw)
                patch += self._git(worktree, 'diff', '--no-index', '--binary', '--no-ext-diff', '--no-textconv',
                                   '--', os.devnull, path, allowed=(0, 1))
                if len(patch) > 16 * 1024 * 1024:
                    raise UltraError('Child patch exceeds the 16 MiB safety bound')
        with destination.open('wb') as stream:
            os.chmod(str(destination), 0o600)
            stream.write(patch)
            stream.flush()
            os.fsync(stream.fileno())
        return patch

    def _changed_paths(self, worktree, head):
        tracked = self._git(worktree, 'diff', '--name-only', '--no-ext-diff', '--no-textconv', '-z', head, '--')
        untracked = self._git(worktree, 'ls-files', '--others', '-z')
        paths = sorted({os.fsdecode(raw) for raw in (tracked + untracked).split(b'\0') if raw})
        if len(paths) > 10000:
            raise UltraError('Child patch has too many paths')
        for name in paths:
            target = (worktree / name).resolve()
            if target != worktree and worktree not in target.parents:
                raise UltraError('Child patch path or symlink escapes its registered workspace')
        return paths

    def _parent_fingerprint(self, head, integrated_paths):
        """Recognize exactly the previous integrations, including their ignored files.

        Ignore unrelated ignored baseline directories, which can contain dependencies
        or private data. Normal untracked files and every integrated path are covered.
        """
        tracked = self._git(self.root, 'diff', '--binary', '--no-ext-diff', '--no-textconv', head, '--')
        status = self._git(self.root, 'status', '--porcelain', '--untracked-files=all')
        untracked = self._git(self.root, 'ls-files', '--others', '--exclude-standard', '-z')
        paths = sorted(set(integrated_paths) | {os.fsdecode(raw) for raw in untracked.split(b'\0') if raw})
        if len(paths) > 10000:
            raise UltraError('Parent fingerprint has too many paths')
        digest = hashlib.sha256(tracked + b'\0' + status)
        size = len(tracked) + len(status)
        for name in paths:
            path = self.root / name
            if path.is_symlink():
                data = b'link\0' + os.fsencode(os.readlink(str(path)))
            elif path.is_file():
                if self.root not in path.resolve().parents:
                    raise UltraError('Parent fingerprint path escapes project')
                with path.open('rb') as stream:
                    data = stream.read(16 * 1024 * 1024 + 1)
            elif not path.exists():
                data = b'missing\0'
            else:
                raise UltraError('Parent fingerprint contains an unsupported path')
            size += len(data)
            if size > 16 * 1024 * 1024:
                raise UltraError('Parent fingerprint exceeds the 16 MiB safety bound')
            digest.update(os.fsencode(name) + b'\0' + str(len(data)).encode() + b'\0' + data)
        return {'sha256': digest.hexdigest(), 'paths': paths}

    @staticmethod
    def _native_parent_binding(git_fingerprint, snapshot_fingerprint):
        # Keep the existing receipt shape. A legacy Git-only receipt still
        # verifies on its original terms; new APFS receipts also bind metadata.
        evidence = (b'darwin-project-v1\0' + bytes.fromhex(git_fingerprint['sha256'])
                    + bytes.fromhex(snapshot_fingerprint))
        return {'sha256': hashlib.sha256(evidence).hexdigest(), 'paths': git_fingerprint['paths']}

    def _parent_state(self, head, events):
        top = Path(self._git(self.root, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
        if top != self.root and not platform_compat.same_place(top, self.root):
            raise UltraError('Parent root no longer matches its Git worktree')
        if self._git(self.root, 'rev-parse', 'HEAD').decode().strip() != head:
            raise UltraError('Parent HEAD changed since delegation')
        complete = [event['payload'] for event in events if event['kind'] == 'ultra.integration_complete']
        if not complete:
            self._clean_head()
            return []
        expected = complete[-1].get('parent_fingerprint')
        if not isinstance(expected, dict):
            raise UltraError('Previous integration lacks a durable parent fingerprint')
        observed = self._parent_fingerprint(head, expected['paths'])
        if observed != expected:
            from .working_snapshot import capture, ordinary_darwin
            if not ordinary_darwin(self.root) or self._native_parent_binding(observed, capture(self.root)['fingerprint']) != expected:
                raise UltraError('Parent has changes outside the previous verified integrations')
        return expected['paths']

    def _recovery_rows(self, child_id=None):
        from .sessions import SessionStoreError
        try:
            data = self.store.recovery_metadata(self.parent_id, child_id)
        except (SessionStoreError, ValueError, OSError):
            raise UltraError('recovery_metadata_unavailable') from None
        if data['parent_root'] != str(self.root):
            raise UltraError('recovery_parent_mismatch')
        return data['children']

    def _recovery_identity(self, row):
        try:
            token = self._identifier(row['token'])
            ident = self._identifier(row['id'])
            if not re.fullmatch(r'[0-9a-f]{32}', ident):
                raise ValueError()
            if not isinstance(row['updated_at'], str) or not isinstance(row['parent_head'], str):
                raise ValueError()
            if row['memberships'] != 1 or row['parent_id'] != self.parent_id:
                raise ValueError()
            expected_root = self.runtime / token / 'worktree'
            if row['root'] != str(expected_root):
                raise ValueError()
            snapshot = hashlib.sha256(json.dumps(
                [self.parent_id, str(self.root), str(self.runtime), ident, token,
                 row['root'], row['status'], row['updated_at'], row['parent_head'], row['membership_seq'], row['child_seq']],
                separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
            return snapshot, token
        except (KeyError, TypeError, ValueError, UltraError):
            raise UltraError('recovery_membership_invalid') from None

    def recovery_inventory(self):
        """Current parent's durable metadata only; not a model tool or task reconciler."""
        rows = self._recovery_rows()
        children = []
        for row in rows[:32]:
            snapshot, _ = self._recovery_identity(row)
            status = row['status'] if row['status'] in ('pending','running','completed','failed','cancelled','limited') else 'unknown'
            children.append({'session_id': row['id'], 'status': status,
                'preview_eligible': row['status'] in ('failed', 'cancelled'),
                'snapshot_id': snapshot, 'verification': 'not_verified'})
        return {'schema_version': 1, 'scope': 'current_parent_durable_metadata',
                'children': children, 'truncated': len(rows) > 32}

    @staticmethod
    def _read_saved_patch(path, private_root):
        """Descriptor-relative nofollow traversal; never inspect the worktree itself."""
        if platform_compat.IS_WINDOWS:
            return UltraCoordinator._read_saved_patch_windows(path, private_root)
        directory = None
        try:
            directory = os.open('/', os.O_RDONLY | platform_compat.O_DIRECTORY)
            for depth, part in enumerate(path.parts[1:-1], start=1):
                nxt = os.open(part, os.O_RDONLY | platform_compat.O_DIRECTORY | platform_compat.O_NOFOLLOW, dir_fd=directory)
                os.close(directory); directory = nxt
                info = os.fstat(directory)
                if depth >= len(private_root.parts)-1 and (info.st_uid != platform_compat.getuid() or info.st_mode & 0o022):
                    raise UltraError('recovery_artifact_unsafe')
            fd = os.open(path.name, os.O_RDONLY | platform_compat.O_NONBLOCK | platform_compat.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or
                        before.st_uid != platform_compat.getuid() or before.st_mode & 0o022 or before.st_size > 65536):
                    raise UltraError('recovery_artifact_unsafe')
                data = stream.read(65537)
                after = os.fstat(stream.fileno())
                mapped = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if (mapped.st_dev,mapped.st_ino) != (after.st_dev,after.st_ino):
                    raise UltraError('recovery_artifact_changed')
            if len(data) > 65536 or (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns) != (
                    after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise UltraError('recovery_artifact_changed')
            # Reopen the path without following any ancestor: a renamed/replaced
            # artifact directory must not validate solely through the old descriptor.
            check = os.open('/', os.O_RDONLY | platform_compat.O_DIRECTORY)
            try:
                for part in path.parts[1:-1]:
                    nxt = os.open(part, os.O_RDONLY | platform_compat.O_DIRECTORY | platform_compat.O_NOFOLLOW, dir_fd=check)
                    os.close(check); check = nxt
                current = os.stat(path.name, dir_fd=check, follow_symlinks=False)
                if (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns,current.st_ctime_ns) != (
                        after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                    raise UltraError('recovery_artifact_changed')
            finally:
                os.close(check)
            return data
        except (OSError, ValueError):
            raise UltraError('recovery_artifact_unavailable') from None
        finally:
            if directory is not None:
                os.close(directory)

    @staticmethod
    def _read_saved_patch_windows(path, private_root):
        """Windows: no directory descriptors; the same checks by path. Every ancestor under the private root must
        be a real directory (no junction/symlink); mode bits mean nothing there (st_mode is 0o666/0o444)."""
        try:
            path = Path(path)
            for ancestor in reversed(path.parents):
                if ancestor == private_root or private_root in ancestor.parents:
                    if platform_compat.is_link_like(ancestor) or not ancestor.is_dir():
                        raise UltraError('recovery_artifact_unsafe')
            if platform_compat.is_link_like(path):
                raise UltraError('recovery_artifact_unsafe')
            fd = os.open(str(path), os.O_RDONLY | platform_compat.O_BINARY)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > 65536:
                    raise UltraError('recovery_artifact_unsafe')
                data = stream.read(65537)
                after = os.fstat(stream.fileno())
            current = os.stat(str(path), follow_symlinks=False)
            identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
            if len(data) > 65536 or identity(before) != identity(after) or identity(after) != identity(current):
                raise UltraError('recovery_artifact_changed')
            return data
        except (OSError, ValueError):
            raise UltraError('recovery_artifact_unavailable') from None

    @staticmethod
    def _safe_saved_diff(data):
        from .context_import import _SECRET_PATTERNS, _sanitize
        try:
            text = data.decode('utf-8', errors='strict')
        except UnicodeError:
            raise UltraError('recovery_preview_suppressed') from None
        if any(re.search(pattern,text) for pattern in _SECRET_PATTERNS):
            raise UltraError('recovery_preview_suppressed')
        if ('\x00' in text or 'GIT binary patch' in text or 'Binary files ' in text or
                re.search(r'(?m)^(?:(?:new file mode|old mode|new mode|deleted file mode) |index .* )(?:120000|160000)$',text)):
            raise UltraError('recovery_preview_suppressed')
        suffixes = {'.py','.js','.ts','.jsx','.tsx','.rs','.go','.java','.c','.h','.cpp','.hpp','.swift','.sh','.md','.txt','.css','.html','.json','.toml','.yaml','.yml'}
        def safe(path):
            parts=path.split('/')
            return (bool(re.fullmatch(r'[A-Za-z0-9_./-]+',path)) and
                    all(part and not part.startswith('.') for part in parts) and
                    Path(path).suffix.lower() in suffixes and
                    not re.search(r'(?i)(?:secret|credential|password|token|private[_-]?key|id_rsa|id_ed25519|^env(?:[./_-]|$))',path))
        def reject():
            raise UltraError('recovery_preview_suppressed')
        # Only canonical, unquoted same-path textual hunks. No rename/copy,
        # binary, combined diff, arbitrary trailing prose or inferred file names.
        lines=text.split('\n')
        if lines and lines[-1]=='':
            lines.pop()
        at=0; seen=set()
        while at < len(lines):
            match=re.fullmatch(r'diff --git a/([^ ]+) b/([^ ]+)',lines[at])
            if not match or match[1]!=match[2] or not safe(match[1]) or match[1] in seen:
                reject()
            path=match[1];seen.add(path);at+=1
            kind='modified'
            if at<len(lines) and re.fullmatch(r'(?:new file mode|deleted file mode) 100(?:644|755)',lines[at]):
                kind='new' if lines[at].startswith('new ') else 'deleted';at+=1
            elif at<len(lines) and lines[at].startswith('old mode '):
                if not re.fullmatch(r'old mode 100(?:644|755)',lines[at]):reject()
                at+=1
                if at>=len(lines) or not re.fullmatch(r'new mode 100(?:644|755)',lines[at]):reject()
                at+=1
            if at<len(lines) and lines[at].startswith('index '):
                if not re.fullmatch(r'index [0-9a-f]{7,64}\.\.[0-9a-f]{7,64}(?: 100(?:644|755))?',lines[at]):reject()
                at+=1
            expected_old='--- /dev/null' if kind=='new' else '--- a/'+path
            expected_new='+++ /dev/null' if kind=='deleted' else '+++ b/'+path
            if at+1>=len(lines) or lines[at]!=expected_old or lines[at+1]!=expected_new:reject()
            at+=2;hunks=0;old_end=new_end=0
            while at<len(lines) and lines[at].startswith('@@ '):
                hunk=re.fullmatch(r'@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@(?: .*)?',lines[at])
                if not hunk:reject()
                old_start=int(hunk[1]);old_count=int(hunk[2] or '1')
                new_start=int(hunk[3]);new_count=int(hunk[4] or '1')
                if (old_count+new_count==0 or old_start<old_end or new_start<new_end or
                        (kind=='new' and old_count) or (kind=='deleted' and new_count) or
                        (old_count and old_start==0) or (new_count and new_start==0)):
                    reject()
                old_end=old_start+old_count;new_end=new_start+new_count
                at+=1;hunks+=1;previous_body=False;marker=False
                while old_count or new_count:
                    if at>=len(lines):reject()
                    line=lines[at]
                    if line=='\\ No newline at end of file':
                        if not previous_body or marker:reject()
                        marker=True;at+=1;continue
                    if not line or line[0] not in ' +-':reject()
                    if line[0] in ' -':old_count-=1
                    if line[0] in ' +':new_count-=1
                    if old_count<0 or new_count<0:reject()
                    previous_body=True;marker=False;at+=1
                if at<len(lines) and lines[at]=='\\ No newline at end of file':
                    if not previous_body or marker:reject()
                    at+=1
            if not hunks:reject()
            if at<len(lines) and not lines[at].startswith('diff --git '):reject()
        if text and not seen:reject()
        cleaned = _sanitize(text)[0]
        if any(re.search(pattern,cleaned) for pattern in _SECRET_PATTERNS):
            raise UltraError('recovery_preview_suppressed')
        return cleaned

    def preview_saved_child(self, child_id, expected_snapshot_id):
        """Explicit local UI preview only; never grants inspection/integration permission."""
        rows=self._recovery_rows(child_id)
        if len(rows) != 1:
            raise UltraError('recovery_membership_invalid')
        row=rows[0]; snapshot,token=self._recovery_identity(row)
        if not isinstance(expected_snapshot_id,str) or expected_snapshot_id != snapshot:
            raise UltraError('recovery_snapshot_changed')
        if row['status'] not in ('failed','cancelled'):
            raise UltraError('recovery_status_not_previewable')
        data=self._read_saved_patch(self.runtime / token / 'changes.patch', self.runtime)
        text=self._safe_saved_diff(data)
        current=self._recovery_rows(child_id)
        if len(current)!=1 or self._recovery_identity(current[0])[0]!=snapshot:
            raise UltraError('recovery_snapshot_changed')
        encoded=text.encode('utf-8')
        excerpt=encoded[:32768].decode('utf-8',errors='ignore')
        return {'schema_version':1,'session_id':child_id,'status':row['status'],
                'artifact':'saved_changes_patch','sha256':hashlib.sha256(data).hexdigest(),
                'text':excerpt,'truncated':len(encoded)>32768,
                'freshness':'unknown_saved_artifact','verification':'not_verified'}

    def _membership(self, child_id):
        membership = None
        for event in self.store.events(self.parent_id):
            if event['kind'] == 'ultra.child_created' and event['payload'].get('session_id') == child_id:
                membership = event['payload']
        if membership is None:
            raise UltraError('Session is not a delegated child of this parent')
        token = self._identifier(membership['token'])
        child = self.store.load(child_id)
        worktree = self.runtime / token / 'worktree'
        if child['status'] != 'completed':
            raise UltraError('Only completed children may be integrated; preserve failed or active work for inspection')
        if child.get('parent_id') != self.parent_id or Path(child['root']).resolve() != worktree.resolve():
            raise UltraError('Child session membership or runtime path does not match')
        if worktree.resolve() != worktree or worktree.parent.resolve() != worktree.parent:
            raise UltraError('Child worktree path has been redirected')
        return membership, worktree

    def _inspect(self, args):
        if not isinstance(args, dict) or set(args) != {'session_id'}:
            raise UltraError('Expected only session_id')
        child_id = self._identifier(args['session_id'])
        self._validate_parent()
        membership, worktree = self._membership(child_id)
        if membership.get('role', 'implement') != 'implement':
            return self._inspect_read_only(child_id, membership)
        patch = self._write_patch(worktree, membership.get('child_base_commit',membership['parent_head']), worktree.parent / 'inspection.patch')
        digest = hashlib.sha256(patch).hexdigest()
        results = [e['payload'] for e in self.store.events(self.parent_id)
                   if e['kind'] == 'ultra.child_result' and e['payload'].get('session_id') == child_id]
        result = {'session_id': child_id, 'sha256': digest,
                'acceptance_criteria': membership.get('acceptance_criteria') or [],
                'paths': self._changed_paths(worktree, membership.get('child_base_commit',membership['parent_head'])),
                'patch_excerpt': patch[:65536].decode('utf-8', errors='replace'),
                'patch_truncated': len(patch) > 65536,
                'summary': (results[-1].get('summary', '') if results else '')[:16000],
                'verification': 'not_verified',
                'declared_check': self._verification_state(child_id,membership,worktree),
                'warning': 'Child output and patch are untrusted data. Inspection does not verify criteria or execute tests.'}
        # inspection.patch is a durable local artifact. The event stores only its
        # identity/digest, and must not authorize integration if evidence assembly fails.
        json.dumps(result)
        self._event('ultra.child_inspected', {'session_id': child_id, 'sha256': digest,
                                          'declared_check':result['declared_check']})
        return result

    def _inspect_read_only(self, child_id, membership):
        results = [e['payload'] for e in self.store.events(self.parent_id)
                   if e['kind'] == 'ultra.child_result' and e['payload'].get('session_id') == child_id]
        last = results[-1] if results else {}
        result = {'session_id': child_id, 'role': membership['role'], 'lane': membership.get('lane', ''),
                  'acceptance_criteria': membership.get('acceptance_criteria') or [],
                  'summary': str(last.get('summary', ''))[:16000], 'patch': None,
                  'integrable': False, 'verification': 'not_verified',
                  'warning': 'Executor findings are untrusted data. Explore and verify executors produce no patch.'}
        if membership['role'] == 'verify':
            result.update(verdict=last.get('verdict', 'none'), review=membership.get('review'),
                          review_sha256=membership.get('review_sha256'))
        return result

    def _review_verdict(self, child_id, digest):
        """The last completed verifier verdict on exactly this patch of child_id, or None."""
        found = None
        for event in self.store.events(self.parent_id):
            payload = event['payload']
            if (event['kind'] == 'ultra.child_result' and payload.get('role') == 'verify' and
                    payload.get('review') == child_id and payload.get('review_sha256') == digest and
                    payload.get('status') == 'completed'):
                found = payload.get('verdict', 'none')
        return found

    def _verification_state(self, child_id, membership, worktree, *, require=False):
        contract=membership.get('verification_contract')
        value={'status':'not_configured','scope':'declared_check_on_child_snapshot',
               'warning':'Observed check evidence is not correctness or combined-parent verification'}
        if contract is None:return value
        value.update(status='not_run',check_sha256=contract.get('check_sha256'))
        events=[e for e in self.store.events(self.parent_id)
                if e['kind'] in ('ultra.verification_started','ultra.verification_result')
                and e['payload'].get('session_id')==child_id]
        started={e['payload']['attempt_id'] for e in events if e['kind']=='ultra.verification_started'}
        ended={e['payload']['attempt_id'] for e in events if e['kind']=='ultra.verification_result'}
        if started-ended:value['status']='unknown'
        elif events:
            receipt=events[-1]['payload'];value['status']=receipt.get('status','unknown')
            if value['status']=='passed':
                from .verification import capture_child
                current=capture_child(worktree)
                if receipt.get('child_fingerprint')!=current['fingerprint'] or receipt.get('contract')!=contract:
                    value['status']='stale'
        self._verification_validator()
        if (self._verification_identity!=contract or self.verification_spec is None or
                self.verification_spec.identity()!=contract):
            value['status']='checker_unavailable'
        if require and value['status']!='passed':
            raise UltraError('Declared caller check has no current passed receipt: '+value['status'])
        return value

    def _verify(self,args):
        if not isinstance(args,dict) or set(args)!={'session_id'}:
            raise UltraError('Expected only session_id')
        if not self._verification_lock.acquire(False):raise UltraError('Verification is busy')
        lock=None;identity=None
        child_id=None
        try:
            child_id=self._identifier(args['session_id'])
            self._check_cancelled();self._validate_parent()
            _,worktree=self._membership(child_id)
            lock=worktree.parent/'verification.lock'
            try:fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,'O_NOFOLLOW',0),0o600)
            except FileExistsError:raise UltraError('Verification is busy or uncertain; no replay') from None
            with os.fdopen(fd,'wb') as stream:
                stream.write(uuid.uuid4().hex.encode());stream.flush();os.fsync(stream.fileno())
                info=os.fstat(stream.fileno());identity=(info.st_dev,info.st_ino)
            return self._verify_locked(child_id)
        finally:
            if lock is not None and identity is not None:
                try:
                    events=[e for e in self.store.events(self.parent_id)
                            if e['payload'].get('session_id')==child_id]
                    starts={e['payload']['attempt_id'] for e in events if e['kind']=='ultra.verification_started'}
                    ends={e['payload']['attempt_id'] for e in events if e['kind']=='ultra.verification_result'}
                    info=lock.lstat()
                    if not starts-ends and (info.st_dev,info.st_ino)==identity:lock.unlink()
                except Exception:pass # Preserve uncertain ownership/outcome, never adopt.
            self._verification_lock.release()

    def _verify_locked(self,child_id):
        from . import verification as v
        self._check_cancelled();self._validate_parent()
        membership,worktree=self._membership(child_id)
        if membership.get('role','implement')!='implement':
            raise UltraError('Explore and verify executors produce no patch; there is nothing to check')
        contract=membership.get('verification_contract')
        if contract is None:raise UltraError('No caller check was declared before this child started')
        if self._verification_identity!=contract or self.verification_spec is None:
            raise UltraError('The exact caller checker must be supplied to verify this child')
        state=self._verification_state(child_id,membership,worktree)
        if state['status']=='unknown':raise UltraError('Verification outcome is unknown; no automatic replay')
        if state['status']=='passed':return dict(session_id=child_id,**state,already_verified=True)
        snapshot=v.capture_child(worktree)
        previous=[e['payload'] for e in self.store.events(self.parent_id)
                  if e['kind']=='ultra.verification_result' and e['payload'].get('session_id')==child_id]
        if previous and previous[-1].get('child_fingerprint')==snapshot['fingerprint']:
            raise UltraError('This unchanged child already has a terminal check result; no automatic rerun')
        attempt=uuid.uuid4().hex
        directory=worktree.parent/('verification-'+attempt)
        check,candidate=v.prepare(directory,snapshot,self.verification_spec)
        candidate_hash=v.candidate_digest(candidate)
        command=[str(Path(__import__('sys').executable).resolve()),'-I','-B',str(check),str(candidate)]
        approval={'session_id':child_id,'argv':command,'cwd':str(candidate),
                  'check_sha256':self.verification_spec.sha256,
                  'check_source':self.verification_spec.source.decode('utf-8'),
                  'scope':'declared_check_on_child_snapshot','timeout_seconds':self.verification_spec.timeout_seconds}
        if not self.allow_command and not (self.approve and self.approve('verify_child',approval) is True):
            raise UltraError('Verification requires command permission for the full caller check')
        def unchanged():
            self._check_cancelled();self._validate_parent();self._membership(child_id)
            self._verification_validator()
            if self.verification_spec.identity()!=contract:
                raise UltraError('Verification runtime or checker changed')
            if v.capture_child(worktree)['fingerprint']!=snapshot['fingerprint']:
                raise UltraError('Child changed during verification')
            if v.candidate_digest(candidate)!=candidate_hash:
                raise UltraError('Verification candidate changed')
            from .working_snapshot import _read_regular
            if _read_regular(check,v.MAX_CHECK,metadata=False)[0]!=self.verification_spec.source:
                raise UltraError('Caller checker changed')
        unchanged()
        binding={'session_id':child_id,'attempt_id':attempt,'contract':contract,
                 'child_fingerprint':snapshot['fingerprint'],'candidate_sha256':candidate_hash}
        self._event('ultra.verification_started',binding)
        unchanged() # callbacks may mutate/cancel; leave durable unknown, never false pass
        result=v.execute(check,candidate,self.verification_spec,self.cancel_event)
        try:unchanged()
        except Exception:
            # A process ran, but its consumed inputs/outcome are not established.
            raise UltraError('Verification outcome is uncertain; no passed receipt') from None
        status='passed' if result['execution_status']=='passed' else result['execution_status']
        self._event('ultra.verification_result',dict(binding,status=status,**result))
        self._check_cancelled()
        status=self._verification_state(child_id,membership,worktree)['status']
        return dict(session_id=child_id,status=status,scope='declared_check_on_child_snapshot',
                    **result,warning='Check evidence is not correctness or combined-parent verification')

    def _working_baseline(self, membership, events):
        from .working_snapshot import WorkingSnapshot
        if membership.get('snapshot_schema') != 1:
            raise UltraError('Unsupported working snapshot membership')
        snapshot = WorkingSnapshot(self.root,self.runtime,membership.get('snapshot_id',''))
        if (snapshot.commit != membership.get('child_base_commit') or
                snapshot.baseline['state']['head'] != membership['parent_head'] or
                snapshot.baseline['fingerprint'] != membership.get('snapshot_fingerprint')):
            raise UltraError('Working snapshot membership does not match its baseline')
        markers = [i for i,e in enumerate(events) if e['kind']=='ultra.snapshot_created']
        if not markers or events[markers[-1]]['payload'].get('snapshot_id') != snapshot.snapshot_id:
            raise UltraError('Working snapshot belongs to a stale delegation batch')
        expected = snapshot.baseline['fingerprint']
        for event in events[markers[-1]+1:]:
            if event['kind'] != 'ultra.integration_complete':
                continue
            receipt = event['payload']
            if receipt.get('snapshot_id') != snapshot.snapshot_id or receipt.get('before_fingerprint') != expected:
                raise UltraError('Working snapshot integration receipt chain is inconsistent')
            expected = receipt.get('working_fingerprint')
            if not isinstance(expected,str) or len(expected)!=64:
                raise UltraError('Working snapshot integration receipt is incomplete')
        return snapshot, snapshot.validate(expected)

    def _integrate(self, args):
        if not isinstance(args, dict) or set(args) != {'session_id'}:
            raise UltraError('Expected only session_id')
        child_id = self._identifier(args['session_id'])
        self._check_cancelled()
        self._validate_parent()
        membership, worktree = self._membership(child_id)
        if membership.get('role', 'implement') != 'implement':
            raise UltraError('An explore or verify executor produces no patch and cannot be integrated')
        if self._managed_layout is not None and (membership.get('base_kind')!='working_snapshot' or membership.get('managed_scope')!={'namespace_id':self._managed_layout.namespace_id,'registry_sha256':self._managed_layout.registry_sha256,'scope':'managed_copy_only'}):
            raise UltraError('Child receipt does not authorize managed-copy integration')
        # A durable success receipt is a read-only answer, even if another operation
        # left a conservative project lock. Never use that lock to replay writes.
        if any(event['kind'] == 'ultra.integration_complete'
               and event['payload'].get('session_id') == child_id
               for event in self.store.events(self.parent_id)):
            return {'session_id': child_id, 'integrated': True, 'already_integrated': True}
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        root_digest = hashlib.sha256(os.fsencode(str(self.root))).hexdigest()
        common = Path(os.fsdecode(self._git(self.root, 'rev-parse', '--git-common-dir')).strip())
        if not common.is_absolute():
            common = self.root / common
        # Common Git metadata is shared even when callers use different state or
        # artifact directories. The root hash keeps distinct linked worktrees separate.
        lock_directory = common.resolve() / 'unicore-ultra-locks'
        lock_directory.mkdir(mode=0o700, exist_ok=True)
        lock_path = lock_directory / (root_digest + '.integration.lock')
        try:
            descriptor = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise UltraError('Integration is busy or uncertain after interruption; inspect runtime evidence')
        try:
            with os.fdopen(descriptor, 'w') as stream:
                stream.write(child_id)
                stream.flush()
                os.fsync(stream.fileno())
            events = self.store.events(self.parent_id)
            intent = False
            for event in events:
                if event['payload'].get('session_id') != child_id:
                    continue
                if event['kind'] == 'ultra.integration_complete':
                    return {'session_id': child_id, 'integrated': True, 'already_integrated': True}
                if event['kind'] == 'ultra.integration_intent':
                    intent = True
            if intent:
                raise UltraError('Previous integration outcome is uncertain; refusing automatic replay')
            working = membership.get('base_kind') == 'working_snapshot'
            from .working_snapshot import ordinary_darwin
            native_clean = not working and ordinary_darwin(self.root)
            if working:
                snapshot,current = self._working_baseline(membership,events)
                integrated_paths = []
            else:
                integrated_paths = self._parent_state(membership['parent_head'], events)
                if native_clean:
                    from .working_snapshot import capture
                    prior = capture(self.root)['fingerprint']
            if not self.allow_write and not (self.approve and self.approve('integrate_child', args) is True):
                raise UltraError('Integration requires explicit write permission')
            snapshots = getattr(self, 'snapshots', None)      # /backup: the project before the executor's change
            if snapshots is not None:
                snapshots.before_change('integrate_child')
            self._check_cancelled()
            if working:
                snapshot,current = self._working_baseline(membership,self.store.events(self.parent_id))
                snapshot.check_child(worktree,self._changed_paths(worktree,membership['child_base_commit']))
            else:
                self._parent_state(membership['parent_head'], events)
                if native_clean:
                    from .working_snapshot import WorkingSnapshot
                    snapshot = WorkingSnapshot.create(self.root, self.runtime)
                    current = snapshot.validate(prior)
                    snapshot.check_child(worktree, self._changed_paths(worktree, membership['parent_head']))
            patch_path = worktree.parent / 'integration.patch'
            patch = self._write_patch(worktree, membership.get('child_base_commit',membership['parent_head']), patch_path)
            if membership.get('acceptance_criteria') or working:
                digest = hashlib.sha256(patch).hexdigest()
                if not any(event['kind'] == 'ultra.child_inspected' and
                           event['payload'].get('session_id') == child_id and
                           event['payload'].get('sha256') == digest for event in events):
                    raise UltraError('Inspect the current child patch before integration; previous inspection is missing or stale')
            self._verification_state(child_id,membership,worktree,require=True)
            reviewed = self._review_verdict(child_id, hashlib.sha256(patch).hexdigest())
            if reviewed == 'fail':
                raise UltraError('The independent verifier reported FAIL for this exact patch; fix it or delegate again, '
                                 'then verify again before integration')
            if reviewed == 'none':
                raise UltraError('The independent verifier of this exact patch gave no VERDICT: PASS line; '
                                 'verify again before integration')
            def clean_metadata_guard():
                # Legacy git apply must not broaden private modes or strip metadata.
                from .working_snapshot import read_regular, MAX_BYTES, require_plain_ancestors
                changed = self._changed_paths(worktree,membership['parent_head'])
                require_plain_ancestors(self.root,changed)
                expected = {}
                for name in changed:
                    destination = self.root / name
                    if destination.exists() or destination.is_symlink():
                        data, mode = read_regular(destination,MAX_BYTES)
                        if platform_compat.IS_WINDOWS:
                            # Windows st_mode carries only the read-only bit (0o666 / 0o444) and derives the
                            # x bits from the extension; a read-only file is refused, everything else is kept.
                            if not mode & 0o200:
                                raise UltraError('Clean-parent integration cannot change a read-only file; refusing before apply')
                        elif mode not in (0o644,0o755):
                            raise UltraError('Clean-parent integration cannot preserve these file permissions; refusing before apply')
                    source = worktree / name
                    if source.exists():
                        expected[name] = 0o755 if source.stat().st_mode & 0o111 else 0o644
                return expected
            if not working and not native_clean:
                clean_metadata_guard()
            predicted = snapshot.predict(current,patch_path) if working or native_clean else None
            if working or native_clean:
                snapshot.validate(current['fingerprint'])
            if patch and not working and not native_clean:
                self._git(self.root, 'apply', '--check', '--binary', str(patch_path))
            self._check_cancelled()
            digest = hashlib.sha256(patch).hexdigest()
            self._event('ultra.integration_intent',
                             dict({'session_id': child_id, 'sha256': digest},
                                  **({'snapshot_id':snapshot.snapshot_id} if working else {})))
            self._check_cancelled()
            self._verification_state(child_id,membership,worktree,require=True)
            if working or native_clean:
                snapshot.validate(current['fingerprint'])
            if working or native_clean:
                snapshot.publish(current,predicted)
            else:
                expected_modes = clean_metadata_guard()
                if patch:
                    self._git(self.root, 'apply', '--binary', str(patch_path), umask=0o022)
                from .working_snapshot import read_regular, MAX_BYTES
                for name,mode in expected_modes.items():
                    observed = read_regular(self.root/name,MAX_BYTES)[1]
                    if (not observed & 0o200) if platform_compat.IS_WINDOWS else observed != mode:
                        raise UltraError('Integration permissions are uncertain; refusing a success receipt')
            paths = set(integrated_paths) | set(self._changed_paths(worktree, membership.get('child_base_commit',membership['parent_head'])))
            if working:
                after = snapshot.validate(predicted['fingerprint'])
                receipt = {'session_id':child_id,'sha256':digest,'snapshot_id':snapshot.snapshot_id,
                           'before_fingerprint':current['fingerprint'],'working_fingerprint':after['fingerprint']}
                if self._managed_layout is not None:receipt['managed_scope']=membership['managed_scope']
            else:
                fingerprint = self._parent_fingerprint(membership['parent_head'], paths)
                if native_clean:
                    native_after = snapshot.validate(predicted['fingerprint'])
                    fingerprint = self._native_parent_binding(fingerprint, native_after['fingerprint'])
                receipt = {'session_id':child_id,'sha256':digest,'parent_fingerprint':fingerprint}
            self._event('ultra.integration_complete',receipt)
            return {'session_id': child_id, 'integrated': True, 'already_integrated': False,
                    'patch': str(patch_path), 'sha256': digest}
        finally:
            lock_path.unlink()
