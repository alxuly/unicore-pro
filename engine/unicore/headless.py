"""`unicore run "task"`: one task without the interactive interface, for scripts and CI (like `claude -p`).

- stdout: the final answer only (or, with --json, one JSON object at the end); progress goes to stderr only with
  --verbose; errors are one line on stderr.
- Nothing is approved interactively. Writes need --allow-write and follow the YOLO rules of the permission
  ladder (whole-file overwrite, replace_all, sensitive/reserved paths always need a person); commands need
  --allow-command. A denied action is reported and the run ends with exit code 2.
- Exit codes: 0 done · 1 failed · 2 needs approval or blocked · 3 outcome unknown (the action journal holds an
  unresolved action: inspect with `unicore chat --tui` → /recover; never retried here) or the turn limit was
  reached (resume continues) · 130 stopped.
- `--resume SESSION` continues a saved session; `-` reads the task from stdin; `--image PATH` attaches images.
- Memory, lessons and the background review work as in chat (unless --no-memory / --no-review); the review runs
  after the answer is printed and the process waits for it (bounded by its own time limit).
"""
import contextlib
import io
import json
import sys
import time

EXIT = {'done': 0, 'failed': 1, 'needs_approval': 2, 'blocked': 2, 'unknown': 3, 'limited': 3, 'cancelled': 130}
WRITE_TOOLS = ('write_file', 'edit_file', 'multi_edit')


def enabled(args):
    """Headless applies to plain `run` launches; Office and managed launches keep their own one-shot path."""
    return (getattr(args, 'command', None) == 'run' and not getattr(args, 'office_config', None)
            and not getattr(args, 'managed_namespace', None) and not getattr(args, 'managed_office_fresh', False)
            and not getattr(args, 'managed_office_resume', False))


def _short(value, limit=160):
    text = ''.join(c for c in str(value) if c.isprintable() or c == ' ')
    return text if len(text) <= limit else text[:limit - 1] + '…'


class HeadlessGate:
    """The permission ladder's rules for a run without a person: --allow-write = YOLO writes, --allow-command =
    commands. Everything else (and every unusual write) is refused, never asked."""

    def __init__(self, allow_write, allow_command):
        self.allow_write, self.allow_command = bool(allow_write), bool(allow_command)
        self.mode = 'yolo_plus' if self.allow_write and self.allow_command else 'yolo' if self.allow_write else 'default'

    def auto_approves(self, core, name, kind, arguments):
        from .permission_modes import write_is_routine, _safe_arguments, _COMMAND_TOOLS
        if kind == 'write':
            return self.allow_write and write_is_routine(core, name, arguments)
        if kind == 'command':
            return self.allow_command and name in _COMMAND_TOOLS and _safe_arguments(arguments)
        return False

    def instruction(self):
        if self.mode == 'yolo_plus':
            from .autonomy import PLUS_INSTRUCTION
            return PLUS_INSTRUCTION
        return None


class Headless:
    def __init__(self, args):
        self.args = args
        self.json = bool(getattr(args, 'json', False))
        self.verbose = bool(getattr(args, 'verbose', False))
        self.terminal_obj = None
        self.agent = self.tools = self.store = self.session_id = self.profile = self.config_path = None
        self.status = None
        self.error = None
        self.answer = None
        self.steps = []
        self.files = []
        self.denied = []
        self.review = None
        self._intents = {}
        self._printed = False
        self._hook_results = []
        from . import provider as _provider_module
        _provider_module.RETRY_LISTENER = self.progress if self.verbose else None

    # --- output -------------------------------------------------------------------------------------------
    def progress(self, text):
        if self.verbose:
            from .cli import display
            print('[unicore] ' + display(text), file=sys.stderr, flush=True)

    # --- wiring from cli._run_session ---------------------------------------------------------------------
    def terminal(self, cancel, state_dir):
        from .cli import Terminal
        owner = self

        class HeadlessTerminal(Terminal):
            headless = owner

            def event(inner, kind, payload):
                owner.event(kind, payload)

            def approve(inner, name, arguments, *, timeout=None):
                return owner.approve(name, arguments)

            def ask_questions(inner, questions):
                return None              # nobody at a headless run: ask_user tells the model to decide itself

            def notice(inner, text):
                owner.progress(text)

        terminal = HeadlessTerminal(cancel, state_dir)
        header = terminal.ui.header

        def quiet_header(*args, **kwargs):
            # The status context only; bind() prints one line of its own with --verbose.
            with contextlib.redirect_stderr(io.StringIO()):
                return header(*args, **kwargs)
        terminal.ui.header = quiet_header
        terminal.ui.footer = lambda: None
        self.terminal_obj = terminal
        return terminal

    def bind(self, agent, tools, store, session_id, profile, config_path):
        self.agent, self.tools, self.store, self.session_id = agent, tools, store, session_id
        self.profile, self.config_path = profile, config_path
        gate = HeadlessGate(getattr(self.args, 'allow_write', False), getattr(self.args, 'allow_command', False))
        tools.permission_gate = gate
        agent.mode_instruction = gate.instruction
        self.progress('Сессия ' + session_id + ' · ' + _short(getattr(profile, 'model', '')) + ' · права: '
                      + {'default': 'только чтение', 'yolo': 'правки (YOLO)', 'yolo_plus': 'правки и команды (YOLO+)'}[gate.mode])

    # --- events and approvals -----------------------------------------------------------------------------
    def event(self, kind, payload):
        if kind == 'tool_intent' and not payload.get('session_id'):
            self._intents[payload.get('id')] = (payload.get('name'), payload.get('arguments'))
            from .tool_labels import intent_line
            try:
                line = intent_line(payload.get('name'), payload.get('arguments'))[0]
            except Exception:  # noqa: BLE001
                line = str(payload.get('name'))
            self.steps.append({'tool': payload.get('name'), 'summary': _short(line), 'ok': None})
            self.progress('▸ ' + line)
        elif kind == 'tool_result' and not payload.get('session_id'):
            name, args = self._intents.pop(payload.get('id'), (payload.get('name'), {}))
            try:
                data = json.loads(payload.get('result'))
            except (TypeError, ValueError):
                data = None
            ok = isinstance(data, dict) and data.get('ok') is not False and 'error' not in data
            for step in reversed(self.steps):
                if step['tool'] == name and step['ok'] is None:
                    step['ok'] = ok
                    if not ok and isinstance(data, dict) and isinstance(data.get('error'), dict):
                        step['error'] = _short(data['error'].get('code') or data['error'].get('message'), 80)
                    break
            if ok and name in WRITE_TOOLS and isinstance(args, dict):
                path = data.get('path') if isinstance(data.get('path'), str) else args.get('path')
                if isinstance(path, str) and path not in self.files:
                    self.files.append(path)
            self._journal(name, args if isinstance(args, dict) else {}, data)
            error = data.get('error') if isinstance(data, dict) else None
            self.progress(('  ✓ ' if ok else '  ✗ ') + str(name)
                          + ((' · ' + _short(error.get('code') or error.get('message'), 80)) if isinstance(error, dict) else ''))
        elif kind == 'hook_result':
            from .hooks import step_line
            self._hook_results.append({key: payload.get(key) for key in ('event', 'command', 'status', 'exit_code', 'output')})
            self.progress(step_line(payload).strip())
        elif kind == 'provider_start':
            self.progress('запрос к модели · шаг ' + str(payload.get('turn', '?')))
        elif kind.startswith('ultra.') and self.verbose:
            self.progress(kind)

    def _journal(self, name, args, data):
        """A failed step goes to the project's mistakes journal, as in the full-screen interface."""
        memory = getattr(self.terminal_obj, 'memory', None)
        if memory is None or not isinstance(data, dict) or name in ('update_plan', 'recommend_execution_mode'):
            return
        try:
            if data.get('ok') is False:
                error = data.get('error')
                code = error.get('code') if isinstance(error, dict) else None
                if code in ('cancelled', 'awaiting_person', 'permission_denied'):
                    return
                text = (error.get('message') if isinstance(error, dict) else error) or code or 'ошибка'
                memory.record('tool_error', tool=name, code=code, error=text, path=args.get('path') or args.get('cwd'))
            elif name == 'run_command' and isinstance(data.get('exit_code'), int) and data['exit_code'] != 0:
                argv = args.get('argv')
                memory.record('command_failed', exit_code=data['exit_code'],
                              command=' '.join(map(str, argv))[:160] if isinstance(argv, list) else '')
        except Exception:  # noqa: BLE001 - the journal is a help, never a failure of the run
            pass

    def approve(self, name, arguments):
        """No person to ask: refuse and remember what would have needed approval."""
        entry = {'tool': name}
        if isinstance(arguments, dict):
            if isinstance(arguments.get('path'), str):
                entry['path'] = _short(arguments['path'], 200)
            if isinstance(arguments.get('argv'), list):
                entry['command'] = _short(' '.join(map(str, arguments['argv'])), 200)
            if arguments.get('overwrite') is True or arguments.get('replace_all') is True:
                entry['reason'] = 'overwrite/replace_all always needs a person'
        if name in WRITE_TOOLS and getattr(self.args, 'allow_write', False) and 'reason' not in entry:
            entry['reason'] = 'not a routine write (sensitive, reserved or linked path)'
        self.denied.append(entry)
        memory = getattr(self.terminal_obj, 'memory', None)
        if memory is not None:
            try:
                memory.record('denied', tool=name, path=entry.get('path'))
            except Exception:  # noqa: BLE001
                pass
        self.progress('нужно разрешение: ' + name + (' · ' + entry.get('path', entry.get('command', ''))))
        return False

    # --- the turn -----------------------------------------------------------------------------------------
    def _images(self, prompt):
        paths = getattr(self.args, 'image', None) or []
        if not paths:
            return prompt
        from .images import load, vision_supported, refusal, MAX_IMAGES
        if len(paths) > MAX_IMAGES:
            raise ValueError('Не больше %d изображений в одном сообщении.' % MAX_IMAGES)
        images = [load(path) for path in paths]
        model = getattr(self.profile, 'model', '')
        supported, reason = vision_supported(model, self.config_path)
        if not supported:
            raise ValueError(refusal(model, reason).replace(' Текст остался в поле ввода.', ''))
        extras = getattr(self.agent, 'request_extras', None)
        if extras is None:
            raise ValueError('Изображения недоступны в этом запуске.')
        return prompt + extras.stage_images(images)

    def run_turn(self, prompt, work):
        typed = prompt
        try:
            prompt = self._images(prompt)
        except ValueError as exc:       # nothing was sent
            self.status, self.error = 'failed', _short(str(exc), 600)
            raise
        memory = getattr(self.terminal_obj, 'memory', None)
        if memory is not None:
            try:
                memory.expect_lesson(typed, after_answer=self.args.command == 'resume')
            except Exception:  # noqa: BLE001
                pass
        started = time.monotonic()
        try:
            result, notice = work(prompt)
        except BaseException as exc:
            self.classify(exc)
            raise
        finally:
            extras = getattr(self.agent, 'request_extras', None)
            if extras is not None:
                extras.clear_images()
        self.answer = result if isinstance(result, str) else ''
        self.status = 'needs_approval' if self.denied else 'done'
        if not self.json:
            from .cli import display
            print(display(self.answer), flush=True)
            self._printed = True
        hooks = getattr(self.terminal_obj, 'hooks', None)
        if hooks is not None:
            try:
                hooks.after_turn()
                hooks.flush_display()
            except Exception:  # noqa: BLE001
                pass
        self._review(typed, started)
        return result, notice           # a policy notice (mode recommendation) still goes to stderr

    def _review(self, typed, started):
        review = getattr(self.terminal_obj, 'review', None)
        memory = getattr(self.terminal_obj, 'memory', None)
        if review is None or memory is None:
            return
        try:
            from .memory import CORRECTION_NOTE, looks_like_correction
            turn = {'typed': typed[:4000], 'skill': None, 'error': None, 'typed_by_person': True, 'reaction': False,
                    'corrected': memory.pending_note == CORRECTION_NOTE and looks_like_correction(typed),
                    'elapsed': time.monotonic() - started}
            if review.start(turn, notify=lambda line: self.progress('после ответа · ' + line)):
                self.progress('разбор после ответа…')
                from .self_review import MAX_SECONDS
                review.wait(MAX_SECONDS + 15)
                self.review = (review.last or {}).get('outcome')
        except Exception:  # noqa: BLE001 - the review is a help
            pass

    def classify(self, exc, *, during_turn=True):
        """Status of a failed run. Outside the turn (setup, refused prompt) nothing reached the model."""
        from .attempts import RecoveryRequired
        from .engine import TurnLimitError
        from .execution_policy import PolicyStartError
        self.error = _short(str(exc) or type(exc).__name__, 600)
        if isinstance(exc, KeyboardInterrupt):
            self.status, self.error = 'cancelled', 'остановлено'
        elif isinstance(exc, TurnLimitError):
            self.status = 'limited'
        elif isinstance(exc, RecoveryRequired):
            self.status = 'unknown'
        elif isinstance(exc, PolicyStartError):
            self.status = 'blocked'
        elif during_turn and self._journal_blocked():
            self.status = 'unknown'
        else:
            self.status = 'failed'

    def _journal_blocked(self):
        probe = getattr(self.agent, 'action_recovery_view', None)
        if not callable(probe):
            return False
        try:
            return bool(probe().get('blocked'))
        except Exception:  # noqa: BLE001 - cannot tell: the safe answer is "unknown"
            return True

    # --- the whole run ------------------------------------------------------------------------------------
    def execute(self, flow):
        from .cli import display
        try:
            code = flow()
            if code == 130 and self.status in (None, 'done'):
                self.status, self.error = 'cancelled', 'остановлено'
            elif code not in (0, None) and self.status in (None, 'done'):
                self.status = 'failed'
        except BaseException as exc:  # noqa: BLE001 - every outcome becomes a status and an exit code
            if self.status is None:
                self.classify(exc, during_turn=False)
            if not isinstance(exc, (Exception, KeyboardInterrupt)):
                raise
        if self.status is None:
            self.status = 'failed'
            self.error = self.error or 'задача не выполнена'
        code = EXIT[self.status]
        if self.json:
            print(json.dumps(self.report(code), ensure_ascii=False), flush=True)
        if self.status != 'done' and self.status != 'cancelled':
            print('[unicore]: ' + display(self.message()), file=sys.stderr, flush=True)
        blocked = self._blocked_hooks()
        if blocked:
            # Not a failure of the task: the hooks were skipped. Said every time, so CI notices.
            print('[unicore]: хуки не запускались, нет одобрения: '
                  + display('; '.join(list(dict.fromkeys(item['command'] for item in blocked))[:3]))
                  + '. Одобрите их в unicore chat --tui или запустите с --allow-command.', file=sys.stderr, flush=True)
        return code

    def message(self):
        if self.status == 'needs_approval':
            items = self.denied
            what = '; '.join(_short(item.get('tool', '') + ' ' + item.get('path', item.get('command', '')), 120)
                             for item in items[:5])
            return ('нужно разрешение человека: ' + what + '. Запустите с --allow-write/--allow-command или в '
                    'unicore chat --tui (перезапись и «все вхождения» всегда спрашивают).')
        if self.status == 'unknown':
            return ('исход действия неизвестен; ничего не повторялось. Разберите журнал: unicore resume '
                    + (self.session_id or 'SESSION') + ' --tui → /recover. ' + (self.error or ''))
        if self.status == 'limited':
            return 'достигнут предел ходов; работа сохранена: unicore run --resume ' + (self.session_id or 'SESSION') + ' "продолжай"'
        return self.error or 'ошибка'

    def _blocked_hooks(self):
        hooks = getattr(self.terminal_obj, 'hooks', None)
        return list(getattr(hooks, 'blocked', []) or [])

    def report(self, code):
        report = {'status': self.status, 'exit_code': code, 'answer': self.answer, 'session_id': self.session_id,
                  'steps': self.steps, 'files_changed': self.files, 'approvals_needed': self.denied}
        if self._hook_results:
            report['hooks'] = self._hook_results
        blocked = self._blocked_hooks()
        if blocked:
            report['hooks_not_approved'] = blocked
        if self.error and self.status != 'done':
            report['error'] = self.error
        if self.review:
            report['memory_review'] = self.review
        return report
