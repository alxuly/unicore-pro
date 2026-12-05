"""Session-local topology policy. No providers, processes, resources or task replay.

A model may recommend a mode, never change the active Agent tool schema. Only
an idle, successfully completed owned attempt can commit an automatic transition.
"""
import copy
import json
import threading
import unicodedata


_EVENT = 'execution.policy'
HOLD_STEP = ('Stop now. Call no more tools and do not do this task yourself in this reply: the person is being '
             'asked whether to switch, and the task continues right after their answer. Say in one short sentence '
             'that you propose the office.')
HOLD_ERROR = ('Not executed. You proposed the office for this task and the person is being asked about it. '
              'End your reply now in one short sentence; the task continues after their answer.')


class PolicyStartError(ValueError):
    prompt_not_persisted = True


def without_profile(source):
    """The source of a session without its profile fingerprint: the same model moved to another pod or GPU (new
    address, context, limits) is the same source; cli.check_resume_profile has already refused another model."""
    if not isinstance(source, dict):
        return source
    return {key: value for key, value in source.items() if key != 'profile_sha256'}


class ExecutionPolicy:
    def __init__(self, store, session_id, modes, *, source_identity, validate_source,
                 resumed=False, explicit_mode=None, default_auto=False, validate_mode_source=None, notify=None, setup_proof=None,
                 default_ultra=False):
        self.store, self.session_id, self.modes = store, session_id, modes
        self.source = json.loads(json.dumps(source_identity, allow_nan=False))
        self.validate_source = validate_source
        self.validate_mode_source = validate_mode_source or (lambda mode: None)
        self.notify = notify
        self._lock = threading.RLock()
        self._turn = self._pending = None
        # Set by an interface that asks the person about the office right after the turn (office_offer.py).
        self.ask_person = False
        self.revision = 0
        self.selection = 'auto'
        self._setup_validation = None
        if setup_proof is not None:
            from .session_catalog import SetupProof
            if type(setup_proof) is not SetupProof:
                raise ValueError('Invalid picker setup proof')
        with store.lease(session_id) as setup_lease, store._lock:
            if setup_proof is not None:
                self._setup_validation = lambda: setup_proof.validate(store, lease=setup_lease)
            try:
                self._initialize(resumed, explicit_mode, default_auto, validate_source, default_ultra)
            finally:
                self._setup_validation = None

    def _check_setup(self):
        if self._setup_validation is not None:
            self._setup_validation()

    def _initialize(self, resumed, explicit_mode, default_auto, validate_source, default_ultra=False):
        modes = self.modes
        self._check_setup()
        validate_source()
        self._check_setup()
        prior = self._latest()
        if prior is not None:
            self._restore(prior)
        elif resumed:
            # Do not reinterpret a pre-policy session as permission to auto-switch.
            self.selection = 'manual'
        elif default_ultra and explicit_mode is None and getattr(modes, 'available', False):
            # A fresh full-screen session with executors available: the agent decides per task (ultra.md).
            modes.mode, self.selection = 'multi', 'ultra'
        elif default_auto or explicit_mode == 'auto':
            modes.mode = 'single'
        else:
            # Preserve old --ultra/Office startup; automatic policy is opt-in.
            self.selection = 'manual'
        if explicit_mode is not None:
            self._select(explicit_mode)
        elif prior is None:
            self._commit(modes.mode, self.selection, 'initial', '')

    def _latest(self):
        row = self.store._db.execute(
            "SELECT payload FROM v2_events WHERE session_id=? AND kind=? ORDER BY seq DESC LIMIT 1",
            (self.session_id, _EVENT)).fetchone()
        if row is None:
            return None
        if len(row[0].encode('utf-8')) > 16384:
            raise ValueError('Сохранённая политика слишком велика.')
        return json.loads(row[0])

    def _restore(self, value):
        if (not isinstance(value, dict) or value.get('schema_version') != 1 or
                without_profile(value.get('source')) != without_profile(self.source) or value.get('mode') not in ('single', 'multi') or
                value.get('selection') not in ('manual', 'auto', 'ultra') or
                (value.get('selection') == 'ultra' and value.get('mode') != 'multi') or
                type(value.get('revision')) is not int or value['revision'] < 1):
            raise ValueError('Источник или политика сессии изменились; автоматический перенос запрещён.')
        self.modes.validate_mode(value['mode'])
        self.validate_mode_source(value['mode'])
        self._check_setup()
        self.modes.mode = value['mode']
        self.selection, self.revision = value['selection'], value['revision']
        if value.get('source') != self.source:
            # The same model moved (new address, context, limits): the policy goes on, recorded under the new source.
            self._commit(value['mode'], value['selection'], 'move', 'та же модель на новом месте')

    def _commit(self, mode, selection, actor, reason, cancel_check=None):
        self.modes.validate_mode(mode)
        self.validate_mode_source(mode)
        value = {'schema_version': 1, 'revision': self.revision + 1,
                 'source': self.source, 'mode': mode, 'selection': selection,
                 'actor': actor, 'reason': reason}
        if cancel_check is not None and cancel_check():
            raise ValueError("Автосмена режима отменена.")
        self._check_setup()
        self.store.event(self.session_id, _EVENT, value)
        self.modes.mode, self.selection, self.revision = mode, selection, value['revision']

    def _select(self, value):
        if value not in ('single', 'multi', 'auto', 'ultra'):
            raise ValueError('Режим: single, multi, auto или ultra.')
        if value == 'ultra':
            # Turned on once by the person: delegation tools in every turn, the agent decides per task.
            return self._commit('multi', 'ultra', 'user', '')
        self._commit(self.modes.mode if value == 'auto' else value,
                     'auto' if value == 'auto' else 'manual', 'user', '')

    @property
    def ultra(self):
        return self.selection == 'ultra' and self.modes.mode == 'multi'

    def select(self, value):
        with self._lock:
            if self._turn is not None:
                raise ValueError('Смена режима доступна после завершения задачи.')
            with self.store.lease(self.session_id), self.store._lock:
                self.validate_source()
                prior = self._latest()
                if prior is None or prior['revision'] != self.revision:
                    raise ValueError('Политика изменена другим запуском; откройте сессию заново.')
                self._select(value)

    def begin_turn(self):
        with self._lock, self.store._lock:
            if self._turn is not None:
                raise ValueError('Предыдущая задача ещё активна.')
            self.validate_source()
            prior = self._latest()
            if prior is None or prior['revision'] != self.revision or prior['source'] != self.source:
                raise ValueError('Политика или источник изменены; задача не отправлена.')
            self.validate_mode_source(self.modes.mode)
            generation = self.store._db.execute(
                'SELECT coalesce(max(generation),0) FROM v2_attempts WHERE session_id=?',
                (self.session_id,)).fetchone()[0]
            self._turn = {'generation': generation + 1, 'revision': self.revision}
            self._pending = None

    def validate_owned_turn(self, owner):
        """Runs after Agent.claim under the SAME lease as subsequent dispatch."""
        from .attempts import assert_owner
        with self._lock, self.store._lock:
            try:
                assert_owner(self.store, owner)
                prior = self._latest()
                if (owner.session_id != self.session_id or self._turn is None or
                        owner.generation != self._turn['generation'] or prior is None or
                        prior['revision'] != self._turn['revision'] or prior['source'] != self.source or
                        prior['mode'] != self.modes.mode or prior['selection'] != self.selection):
                    raise ValueError('policy ownership changed')
                self.validate_source()
                self.validate_mode_source(self.modes.mode)
                assert_owner(self.store, owner)
                if self._latest() != prior:
                    raise ValueError('policy changed during validation')
            except Exception as exc:
                raise PolicyStartError('Задача не отправлена: политика или источник изменились до получения блокировки сессии.') from exc

    def register(self, executor):
        executor.add_tool({'type': 'function', 'function': {
            'name': 'recommend_execution_mode',
            'description': ('Recommend single or multi for the NEXT explicit user task. '
                'Does not change tools in this turn, start workers or repeat this task. '
                'Automatic policy applies only after this turn succeeds; manual choice wins.'),
            'parameters': {'type': 'object', 'properties': {
                'target': {'type': 'string', 'enum': ['single', 'multi']},
                'reason': {'type': 'string', 'minLength': 1, 'maxLength': 500}},
                'required': ['target', 'reason'], 'additionalProperties': False}}}, self.recommend)

    def recommend(self, args):
        with self._lock, self.store._lock:
            if (not isinstance(args, dict) or set(args) != {'target', 'reason'} or
                    args['target'] not in ('single', 'multi') or not isinstance(args['reason'], str) or
                    not 1 <= len(args['reason'].strip()) <= 500 or
                    any(unicodedata.category(c).startswith('C') for c in args['reason'])):
                raise ValueError('Недействительная рекомендация режима.')
            self.modes.validate_mode(args['target'])
            row = self.store._db.execute(
                'SELECT generation,nonce,state FROM v2_attempts WHERE session_id=? ORDER BY generation DESC LIMIT 1',
                (self.session_id,)).fetchone()
            if self._turn is None or row is None or row['state'] != 'active' or row['generation'] != self._turn['generation']:
                raise ValueError('Рекомендация требует текущей активной задачи.')
            self._pending = dict(args, nonce=row['nonce'], generation=row['generation'])
            # An extension handler returns its own JSON text (tools.py). A dict that already holds "ok" made the
            # executor's wrapper fail with a TypeError, so the model saw an error after a recorded recommendation.
            waiting = self._waiting()
            if self.ultra:
                return json.dumps({'ok': True, 'status': 'already_available', 'current_mode': 'ultra',
                                   'target': args['target'], 'resource_started': False,
                                   'next_step': ('Ultra is on: delegate_tasks is available in this turn. '
                                                 'Decide yourself and continue the task; nobody is asked.')},
                                  ensure_ascii=False)
            return json.dumps({'ok': True, 'status': 'awaiting_person' if waiting else
                               'pending' if self.selection == 'auto' else 'manual_override',
                               'current_mode': self.modes.mode, 'target': args['target'],
                               'scope': 'next_explicit_user_task', 'resource_started': False,
                               'next_step': HOLD_STEP if waiting else
                               'End your reply now: the person is asked whether to switch.'},
                              ensure_ascii=False)

    def _waiting(self):
        pending = self._pending
        return bool(self.ask_person and pending is not None and pending.get('target') == 'multi' and
                    self.selection == 'manual' and self.modes.mode == 'single' and
                    getattr(self.modes, 'available', False))

    def held(self, name):
        """JSON refusal for a tool call made while the person is being asked about the office, else None.

        The office dialog opens right after this turn and the executors continue the same task, so work done
        now by the single agent would leave them nothing to do. The recommendation itself stays callable:
        recommending "single" withdraws the proposal and lifts the hold.
        """
        with self._lock:
            if name == 'recommend_execution_mode' or not self._waiting():
                return None
        return json.dumps({'ok': False, 'error': {'code': 'awaiting_person', 'message': HOLD_ERROR}})

    def finish_turn(self, *, success, cancelled=False, cancel_check=None):
        """Return truthful notification or None. Discard pending state on every path."""
        with self._lock:
            turn, pending = self._turn, self._pending
            self._turn = self._pending = None
            if turn is None or pending is None or not success or cancelled:
                return None
            with self.store.lease(self.session_id), self.store._lock:
                self.validate_source()
                prior = self._latest()
                row = self.store._db.execute(
                    'SELECT generation,nonce,state FROM v2_attempts WHERE session_id=? ORDER BY generation DESC LIMIT 1',
                    (self.session_id,)).fetchone()
                status = self.store._db.execute('SELECT status FROM v2_sessions WHERE id=?', (self.session_id,)).fetchone()[0]
                if (prior is None or prior['revision'] != turn['revision'] or prior['source'] != self.source or
                        row is None or row['generation'] != pending['generation'] or row['nonce'] != pending['nonce'] or
                        row['state'] != 'closed' or status != 'completed'):
                    return 'Автосмена режима отменена: состояние задачи или политика изменились.'
                if self.selection == 'ultra':
                    return None
                if self.selection == 'manual':
                    return 'Рекомендация режима учтена; сохранён ваш ручной выбор: ' + self.modes.mode + '.'
                if self.modes.mode == pending['target']:
                    return None
                self._commit(pending['target'], 'auto', 'policy', pending['reason'], cancel_check=cancel_check)
            return ('Режим автоматически изменён на ' + self.modes.mode + ' для следующей задачи. '
                    + pending['reason'] + ' Ресурсы не запускались; /mode single или /mode multi закрепляет ручной выбор.')

    def view(self):
        return {'mode': self.modes.mode, 'selection': self.selection, 'ultra': self.ultra,
                'source': copy.deepcopy(self.source)}


def _fire_turn_end(agent, result):
    """Generic plugin hook: a turn finished (plain and TUI alike). Never disturbs the turn's own result."""
    try:
        from . import plugins
        plugins.turn_completed(agent, result)
    except Exception:  # noqa: BLE001 - a plugin never affects task completion
        pass


def run_agent_turn(agent, modes, prompt, cancel_event, *, goal_context=None):
    """Shared plain/TUI boundary; never retry a task if policy commit fails."""
    policy = getattr(modes, 'policy', None)
    if policy is None:
        result = agent.run(prompt) if goal_context is None else agent.run(prompt,goal_context=goal_context)
        _fire_turn_end(agent, result)
        return result, None
    try:
        policy.begin_turn()
    except Exception as exc:
        raise PolicyStartError("Задача не отправлена: источник или политика требуют повторной проверки.") from exc
    try:
        result = agent.run(prompt) if goal_context is None else agent.run(prompt,goal_context=goal_context)
    except BaseException:
        policy.finish_turn(success=False, cancelled=True)
        raise
    _fire_turn_end(agent, result)
    try:
        notice = policy.finish_turn(success=True, cancelled=cancel_event.is_set(), cancel_check=cancel_event.is_set)
    except Exception:
        # Original task completed. A failed policy commit is not a task failure,
        # and must not encourage replay of an already-completed task.
        notice = 'Задача завершена. Автосмена режима не подтверждена; текущий режим сохранён.'
    return result, notice


def validate_owned_policy(tools, store, owner):
    from .mode_tools import ModeTools
    if type(tools) is not ModeTools or getattr(tools, 'policy', None) is None:
        return
    policy = tools.policy
    if type(policy) is not ExecutionPolicy or policy.store is not store or policy.modes is not tools:
        raise PolicyStartError('Задача не отправлена: политика не принадлежит этой сессии.')
    policy.validate_owned_turn(owner)
