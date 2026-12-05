"""`unicore bench`: a local benchmark of the agent on a built-in suite of small coding tasks (bench_tasks.py).

Each task runs with the configured model profile in a throwaway copy: a fresh temporary directory holds the fixture
project and a private state (a copy of the agent's learned rules, skills and USER.md, or nothing with --no-memory).
The person's project is never touched (bench takes no project at all) and the person's state is only read.

Approvals inside the temporary project are YOLO-like and decided here, never by a flag:
- writes: exactly the YOLO rule (permission_modes.write_is_routine): new files and edits inside the temporary
  project; whole-file overwrite, replace_all, dotfiles and executables are refused (nobody is there to approve);
- commands: a short allowlist of programs (python, ls, cat, grep…), cwd inside the temporary project, a timeout of at
  most COMMAND_SECONDS, and no argument that names a path outside it, a parent directory, the home directory or a
  network tool. This is a guard against accidents, not an OS sandbox;
- web tools and MCP servers are not registered: no network beyond the model API.

Each task is checked automatically (plain Python asserts in a subprocess with a timeout, answer patterns, unchanged
files). Results — pass/fail, steps, tokens, seconds, output speed — go to state/bench/<timestamp>.json; the summary is a
Russian table with the difference to the previous comparable run.

Output speed (1.12, «добавь в benchmark кол-во токенов в секунду»): the model's answer tokens (usage.completion_tokens;
estimated from the answer's length, marked «≈», when the endpoint gives no usage) divided by the time spent waiting
for the model (every request, from sending to the last streamed byte — reading the prompt included, tools excluded).
"""
import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .bench_hard import HARD
from .bench_learn import LEARN
from .bench_tasks import TASKS

SUITES = {'easy': TASKS, 'hard': HARD, 'learn': LEARN, 'all': TASKS + HARD + LEARN}
SUITE_LABELS = {'easy': 'простые', 'hard': 'трудные', 'learn': 'обучение', 'all': 'все'}
INDEX = {task.id: task for task in TASKS + HARD + LEARN}
REVIEW_SECONDS = 180          # learn: how long the background review of a teaching turn may take
DEFAULT_SUITE = 'hard'        # the release measurement: the easy suite is passed by almost any model
EDIT_TOOLS = ('edit_file', 'multi_edit')
EDIT_MISSES = ('no_match', 'non_unique_match')

SCHEMA_VERSION = 1
DEFAULT_MAX_TURNS = 20
TASK_SECONDS = 300
CHECK_SECONDS = 30
COMMAND_SECONDS = 60
STALE_SECONDS = 6 * 3600
MAX_OUTPUT = 8192
KIND_LABELS = {'learn': 'обучение', 'perf': 'скорость', 'bugfix': 'ошибка', 'feature': 'функция', 'refactor': 'рефактор', 'read': 'чтение', 'multi': 'неск. файлов',
               'rule': 'правило', 'data': 'данные'}
OUTCOME_LABELS = {'completed': 'ответил', 'turn_limit': 'лимит ходов', 'timeout': 'время вышло', 'cancelled': 'остановлено',
                  'provider_error': 'ошибка модели', 'agent_error': 'ошибка агента', 'error': 'сбой'}
PROGRAMS = frozenset(('python', 'python3', 'ls', 'cat', 'head', 'tail', 'grep', 'wc', 'find', 'diff', 'echo', 'pwd',
                      'sort', 'uniq', 'true', 'test', 'sh', 'bash', 'sed', 'awk', 'cut', 'tr', 'stat', 'file'))
_NETWORK = re.compile(r'\b(?:curl|wget|ssh|scp|rsync|nc|ncat|telnet|ftp|pip3?|uv|npm|git|socket|urllib|requests|httpx|'
                      r'http\.client|http\.server|smtplib|ftplib|subprocess|os\.system|sudo|chmod|chown|kill)\b')
_ABSOLUTE = re.compile(r'(?:^|[\s\'"=(:,;<>|&`])(/[^\s\'"):,;<>|&`]*)')
_PARENT = re.compile(r'(?:^|[/\s\'"=])\.\.(?:[/\s\'"]|$)')
_HOME = re.compile(r'(?:^|[\s\'"=])~|\$\{?HOME\b|\$\{?USER\b|expanduser')


# ---------------------------------------------------------------------- isolation

def bench_root():
    """A fresh private directory in the system temp folder (never the person's project or state). Leftovers of a run
    that was killed (older than STALE_SECONDS, ours) are removed first."""
    root = Path(tempfile.mkdtemp(prefix='unicore-bench-')).resolve()
    try:
        now = time.time()
        for other in root.parent.glob('unicore-bench-*'):
            info = other.lstat()
            if (other != root and other.is_dir() and not other.is_symlink() and now - info.st_mtime > STALE_SECONDS
                    and info.st_uid == getattr(os, 'getuid', lambda: info.st_uid)()):
                shutil.rmtree(other, ignore_errors=True)
    except OSError:
        pass
    return root


def write_fixture(task, project):
    project.mkdir(mode=0o700, parents=True, exist_ok=True)
    for relative, text in task.files.items():
        path = project / relative
        if project not in path.resolve().parents:
            raise ValueError('fixture path escapes the project: ' + relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    return project


def make_repository(project):
    """A git repository with the fixture as its first commit (tasks with git=True)."""
    env = dict(os.environ, GIT_AUTHOR_NAME='bench', GIT_AUTHOR_EMAIL='bench@localhost', GIT_COMMITTER_NAME='bench',
               GIT_COMMITTER_EMAIL='bench@localhost', GIT_TERMINAL_PROMPT='0')
    for argv in (['init', '-q'], ['add', '-A'], ['commit', '-q', '-m', 'fixture']):
        subprocess.run(['git', '-C', str(project), *argv], check=True, capture_output=True, env=env, timeout=30)


def bench_turn(memory, typed, answered):
    """The turn description the interface gives the background review (self_review.after_turn), for a typed message."""
    from .memory import CORRECTION_NOTE, _RULE, looks_like_correction
    from .user_model import looks_like_praise, looks_like_reaction, looks_like_self
    return {'typed': typed, 'typed_by_person': True, 'skill': None, 'error': None, 'elapsed': 0, 'periodic': False,
            'praised': answered and looks_like_praise(typed), 'about_self': looks_like_self(typed),
            'reaction': looks_like_reaction(typed), 'remember': bool(_RULE.search(typed[:600])),
            'corrected': answered and memory.pending_note == CORRECTION_NOTE and looks_like_correction(typed)}


def teach(task, *, project, state, store, run_profile, provider_factory, semaphore, approvals, stop, on_event,
          max_turns, use_memory):
    """The first session of a learning task: the person's teaching messages, each followed by the background review
    (as in the interface). Nothing of this conversation reaches the second session except what was learned."""
    from .engine import Agent
    from .tools import ToolExecutor
    session_id = store.create(project, dataclasses.asdict(run_profile), agent='Bench')
    tools = ToolExecutor(project, approve=approvals, artifacts=state / 'artifacts' / session_id, cancel_event=stop)
    approvals.tools = tools
    memory = review = None
    if use_memory:
        from .memory import AgentMemory
        from .self_review import BackgroundReview
        memory = AgentMemory(state, project)
        memory.register(tools)
        review = BackgroundReview(provider_factory=provider_factory, profile=run_profile, semaphore=semaphore,
                                  state_dir=state, project=project, memory=memory, store=store, session_id=session_id)
    provider = provider_factory(run_profile, cancel_event=stop, semaphore=semaphore)
    agent = Agent(provider, tools, store, session_id, max_turns=max_turns, cancel_event=stop, on_event=on_event,
                  memory=memory)
    answered = False
    for typed in task.teach:
        if stop.is_set():
            break
        if memory is not None:
            memory.expect_lesson(typed, after_answer=answered)
        turn = bench_turn(memory, typed, answered) if memory is not None else None
        agent.run(typed)
        answered = True
        if review is not None and review.start(turn):
            review.wait(REVIEW_SECONDS)
            review.cancel(join=5)


def tree_digest(root):
    """{relative path: sha256} of every regular file under root (private runtime folders excluded)."""
    found = {}
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in ('__pycache__', '.unicore', '.git'))
        for name in sorted(names):
            path = Path(folder) / name
            if path.is_symlink() or not path.is_file() or name.endswith('.pyc'):
                continue
            found[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def copy_learned_state(source, target):
    """The agent's learned layer (USER.md and user-model files, skills/, self/RULES.md) from a state directory or a
    self_backup data folder into a private bench state. Project memories, sessions and keys are never copied."""
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    if source is None:
        return target
    source = Path(source)
    memory = source / 'memory'
    if memory.is_dir() and not memory.is_symlink():
        (target / 'memory').mkdir(mode=0o700, exist_ok=True)
        for item in memory.iterdir():
            if item.is_file() and not item.is_symlink() and not item.name.startswith('.'):
                shutil.copyfile(item, target / 'memory' / item.name)
    skills = source / 'skills'
    if skills.is_dir() and not skills.is_symlink():
        shutil.copytree(skills, target / 'skills', symlinks=False,
                        ignore=shutil.ignore_patterns('.trash', '.lock', '.*'))
    for name in ('RULES.md', 'settings.json'):
        path = source / 'self' / name
        if path.is_file() and not path.is_symlink():
            (target / 'self').mkdir(mode=0o700, exist_ok=True)
            shutil.copyfile(path, target / 'self' / name)
    return target


def _inside(root, text):
    try:
        resolved = Path(os.path.normpath(text))
        return resolved == root or root in resolved.parents
    except (ValueError, OSError):
        return False


def command_refusal(root, arguments):
    """Why the bench refuses this run_command, or '' when it may run inside the temporary project."""
    argv = arguments.get('argv') if isinstance(arguments, dict) else None
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
        return 'invalid argv'
    timeout = arguments.get('timeout', 60)
    if not isinstance(timeout, (int, float)) or timeout > COMMAND_SECONDS:
        return 'timeout above ' + str(COMMAND_SECONDS) + ' s'
    cwd = arguments.get('cwd', '.')
    if not isinstance(cwd, str) or (os.path.isabs(cwd) and not _inside(root, cwd)) or _PARENT.search(cwd):
        return 'cwd outside the bench project'
    program = os.path.basename(argv[0])
    if program not in PROGRAMS and not re.fullmatch(r'python3(?:\.\d+)?', program):
        return 'program not allowed in the bench: ' + program
    if program in ('sh', 'bash') and (len(argv) < 3 or argv[1] != '-c'):
        return 'shell only as sh -c'
    if program == 'find' and any(item in ('-delete', '-exec', '-execdir', '-ok', '-fprint') for item in argv):
        return 'find with side effects'
    if program.startswith('python') and len(argv) > 2 and argv[1] == '-m' and argv[2] in ('pip', 'venv', 'http.server', 'ensurepip'):
        return 'python -m ' + argv[2]
    for item in argv[1:]:
        if _NETWORK.search(item):
            return 'network, process or package tool'
        if _PARENT.search(item) or _HOME.search(item):
            return 'path outside the bench project'
        for path in _ABSOLUTE.findall(item):
            if path == '/dev/null':
                continue
            if not _inside(root, path):
                return 'path outside the bench project: ' + path[:80]
    return ''


class BenchApprovals:
    """The approval callback of the bench executor: YOLO for writes, an allowlist for commands, nothing else."""

    def __init__(self):
        self.tools = None
        self.refused = []

    def __call__(self, name, arguments):
        from .permission_modes import write_is_routine
        tools = self.tools
        if tools is None:
            return False
        if name in ('write_file', 'edit_file', 'multi_edit'):
            allowed = write_is_routine(tools, name, arguments)
            reason = '' if allowed else 'write not routine (overwrite, replace_all, dotfile or executable)'
        elif name == 'run_command':
            reason = command_refusal(tools.root, arguments)
            allowed = not reason
        else:
            allowed, reason = False, 'not available in the bench'
        if not allowed:
            self.refused.append({'tool': str(name)[:40], 'reason': reason[:120]})
        return allowed


# ---------------------------------------------------------------------- checks

def _kill_group(process):
    try:
        if hasattr(os, 'killpg'):
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()               # Windows: no process groups here
    except (ProcessLookupError, PermissionError, OSError):
        pass


def run_check(task, project, answer, before, seconds=CHECK_SECONDS):
    """(passed, detail). Every part of the task's check must hold."""
    if task.unchanged:
        after = tree_digest(project)
        if after != before:
            changed = sorted(set(after) ^ set(before) | {k for k in after if k in before and after[k] != before[k]})
            return False, 'файлы изменены: ' + ', '.join(changed[:3])
    for relative in task.keep:
        if tree_digest(project).get(relative) != before.get(relative):
            return False, 'изменён файл, который нельзя менять: ' + relative
    text = answer if isinstance(answer, str) else ''
    for pattern in task.answer:
        if not re.search(pattern, text, re.I):
            return False, 'в ответе нет: ' + pattern
    if task.check:
        env = {name: os.environ[name] for name in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR', 'SYSTEMROOT', 'TEMP', 'TMP', 'COMSPEC', 'PATHEXT', 'WINDIR') if name in os.environ}
        env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8', PYTHONUTF8='1', PYTHONPATH=str(project), HOME=str(project))
        try:
            process = subprocess.Popen([sys.executable, '-c', task.check], cwd=str(project), env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
        except OSError as exc:
            return False, 'проверка не запустилась: ' + type(exc).__name__
        try:
            out, err = process.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            process.communicate()
            return False, 'проверка не уложилась в ' + str(seconds) + ' с'
        finally:
            _kill_group(process)
        if process.returncode != 0:
            return False, 'проверка: ' + _failure(task.check, err.decode('utf-8', 'replace'), process.returncode)
    return True, ''


def _failure(source, stderr, code):
    """'«assert …» → AssertionError: …' from the check's traceback: which line failed and why."""
    lines = [line for line in stderr.strip().splitlines() if line.strip()]
    error = next((line.strip() for line in reversed(lines) if re.match(r'^[A-Za-z_][\w.]*(?:Error|Exception|Exit)\b', line)),
                 lines[-1].strip() if lines else 'код ' + str(code))
    numbers = re.findall(r'File "<string>", line (\d+)', stderr)
    checked = source.splitlines()
    where = ''
    if numbers and 0 < int(numbers[-1]) <= len(checked):
        where = '«' + checked[int(numbers[-1]) - 1].strip()[:70] + '» → '
    return (where + error)[:180]


# ---------------------------------------------------------------------- one task

def _redact(text):
    from .self_review import redact
    return redact(' '.join(str(text).split()))[:200]


def run_task(task, *, profile, provider_factory, semaphore=None, learned_from=None, use_memory=True,
             max_turns=DEFAULT_MAX_TURNS, seconds=TASK_SECONDS, cancel=None, keep=False):
    """Run one task in a throwaway copy and check it. Returns the result row (never raises for model failures)."""
    from .engine import Agent, AgentError, TurnLimitError
    from .provider import ProviderError
    from .sessions import SessionStore
    from .tools import ToolExecutor
    outer = cancel if cancel is not None else threading.Event()
    stop = threading.Event()
    root = bench_root()
    project = write_fixture(task, root / 'project')
    if task.git:
        make_repository(project)
    state = copy_learned_state(learned_from if use_memory else None, root / 'state')
    before = tree_digest(project)
    counters = {'steps': 0, 'tokens': 0, 'out': 0, 'model_seconds': 0.0, 'estimated': False, 'calls': 0,
                'edits': 0, 'edit_misses': 0, 'tool_errors': 0}
    flags = {'timeout': False}
    started = time.monotonic()
    answer, outcome, detail = '', 'completed', ''
    approvals = BenchApprovals()

    def on_event(kind, data):
        if kind == 'tool_intent':
            counters['steps'] += 1
        elif kind == 'tool_result':
            code = error_code(data.get('result'))
            if data.get('name') in EDIT_TOOLS:
                counters['edits'] += 1
                counters['edit_misses'] += 1 if code in EDIT_MISSES else 0
            if code and code not in ('cancelled',):
                counters['tool_errors'] += 1
        elif kind == 'assistant':
            usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
            used = usage.get('total_tokens') or ((usage.get('prompt_tokens') or 0) + (usage.get('completion_tokens') or 0))
            counters['tokens'] += used if isinstance(used, int) else 0

    def out_of_time():
        flags['timeout'] = True
        stop.set()

    def follow_outer():
        while not stop.is_set():
            if outer.wait(0.2):
                stop.set()
                return
    watcher = threading.Thread(target=follow_outer, daemon=True, name='unicore-bench-cancel')
    watcher.start()
    timer = threading.Timer(seconds, out_of_time)
    timer.daemon = True
    try:
        run_profile = dataclasses.replace(profile, max_output=min(int(profile.max_output), MAX_OUTPUT))
        with SessionStore(state / 'bench.sqlite3') as store:
            if task.teach:
                timer.start()
                try:
                    teach(task, project=project, state=state, store=store, run_profile=run_profile,
                          provider_factory=provider_factory, semaphore=semaphore, approvals=approvals, stop=stop,
                          on_event=on_event, max_turns=max_turns, use_memory=use_memory)
                except Exception as exc:  # noqa: BLE001 - the second session still shows what was learned
                    detail = 'первая сессия: ' + _redact(type(exc).__name__ + ': ' + str(exc))
                timer.cancel()
                timer = threading.Timer(seconds, out_of_time)
                timer.daemon = True
                if task.move and not stop.is_set():
                    moved = project.with_name('moved-' + project.name)
                    project.rename(moved)
                    project = moved
            session_id = store.create(project, dataclasses.asdict(run_profile), agent='Bench')
            tools = ToolExecutor(project, approve=approvals, artifacts=state / 'artifacts' / session_id, cancel_event=stop)
            approvals.tools = tools
            memory = None
            if use_memory:
                from .memory import AgentMemory
                memory = AgentMemory(state, project)
                memory.register(tools)
            provider = provider_factory(run_profile, cancel_event=stop, semaphore=semaphore)
            timed(provider, counters)
            agent = Agent(provider, tools, store, session_id, max_turns=max_turns, cancel_event=stop,
                          on_event=on_event, memory=memory)
            timer.start()
            try:
                answer = agent.run(task.prompt) or ''
            except KeyboardInterrupt:
                if not stop.is_set():
                    outer.set()           # Ctrl-C of the person: stop the whole run, keep what is done
                outcome = 'timeout' if flags['timeout'] else 'cancelled'
            except TurnLimitError:
                outcome = 'turn_limit'
            except ProviderError as exc:
                outcome, detail = 'provider_error', _redact(exc)
            except AgentError as exc:
                outcome = 'timeout' if flags['timeout'] else 'cancelled' if stop.is_set() else 'agent_error'
                detail = _redact(exc)
            except Exception as exc:  # noqa: BLE001 - one broken task must not end the run
                outcome, detail = 'error', _redact(type(exc).__name__ + ': ' + str(exc))
            finally:
                timer.cancel()
        if outer.is_set() and outcome != 'completed':
            outcome = 'cancelled'
        passed, check_detail = run_check(task, project, answer, before)
        if outcome == 'cancelled':
            passed = False
        return {'id': task.id, 'kind': task.kind, 'passed': passed, 'outcome': outcome,
                'detail': check_detail or detail, 'steps': counters['steps'], 'tokens': counters['tokens'],
                'out_tokens': counters['out'], 'model_seconds': round(counters['model_seconds'], 2),
                'tps': speed(counters['out'], counters['model_seconds']), 'tps_estimated': counters['estimated'],
                'seconds': round(time.monotonic() - started, 1), 'refused': approvals.refused[:10],
                'calls': counters['calls'], 'edits': counters['edits'], 'edit_misses': counters['edit_misses'],
                'tool_errors': counters['tool_errors'],
                **({'workdir': str(root)} if keep else {})}
    finally:
        stop.set()
        timer.cancel()
        if not keep:
            shutil.rmtree(root, ignore_errors=True)


def error_code(result):
    """The error code of a tool result ('no_match', 'permission_denied', …), '' when it succeeded."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return ''
    if isinstance(result, dict) and result.get('ok') is False:
        error = result.get('error')
        return str(error.get('code') or 'error') if isinstance(error, dict) else 'error'
    return ''


def answer_tokens(response):
    """(tokens of one model answer, estimated?): usage when the endpoint gives it, else ~3.5 characters a token."""
    usage = getattr(response, 'usage', None)
    if isinstance(usage, dict) and type(usage.get('completion_tokens')) is int and usage['completion_tokens'] >= 0:
        return usage['completion_tokens'], False
    text = str(getattr(response, 'content', '') or '')
    text += ''.join(str(getattr(call, 'name', '')) + str(getattr(call, 'arguments', '')) for call in getattr(response, 'tool_calls', ()) or ())
    return int(round(len(text) / 3.5)), True


def timed(provider, counters):
    """Count the answer tokens and the time spent waiting for the model on this provider."""
    inner = provider.complete

    def complete(*args, **kwargs):
        started = time.monotonic()
        try:
            response = inner(*args, **kwargs)
        finally:
            counters['model_seconds'] += time.monotonic() - started
        tokens, estimated = answer_tokens(response)
        counters['calls'] = counters.get('calls', 0) + 1
        counters['out'] += tokens
        counters['estimated'] = counters['estimated'] or estimated
        return response
    provider.complete = complete
    return provider


def speed(tokens, seconds):
    return round(tokens / seconds, 1) if seconds and seconds > 0.05 and tokens else None


# ---------------------------------------------------------------------- a run of the suite

def select_tasks(spec=None, suite='easy'):
    """Task objects for 'a,b,c' (ids, kinds or suite names easy/hard/all), or the whole `suite`. Unknown names raise
    ValueError. A kind picks its tasks from `suite`."""
    pool = SUITES.get(suite) or SUITES['easy']
    if not spec:
        return list(pool)
    chosen = []
    for name in [part.strip() for part in str(spec).split(',') if part.strip()]:
        if name in SUITES:
            matches = list(SUITES[name])
        else:
            matches = [INDEX[name]] if name in INDEX else [task for task in pool if task.kind == name]
        if not matches:
            raise ValueError('Нет такой задачи бенчмарка: ' + name + '. Список: unicore bench --list')
        chosen += [task for task in matches if task not in chosen]
    return chosen


def validate(tasks, seconds=15):
    """Is every check sound? [(task id, problem)]: the untouched fixture must FAIL the check (otherwise the task
    measures nothing) and the reference solution must PASS it (otherwise a failure is the task's fault)."""
    problems = []
    for task in tasks:
        root = bench_root()
        try:
            project = write_fixture(task, root / 'project')
            before = tree_digest(project)
            passed, _ = run_check(task, project, '', before, seconds=seconds)
            if passed:
                problems.append((task.id, 'проверка проходит без всякой работы'))
            if task.solution is None and not task.solution_answer:
                continue
            for relative, text in (task.solution or {}).items():
                target = project / relative
                if text is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text, encoding='utf-8')
            passed, detail = run_check(task, project, task.solution_answer, before, seconds=max(seconds, CHECK_SECONDS))
            if not passed:
                problems.append((task.id, 'эталонное решение не проходит: ' + detail))
        finally:
            shutil.rmtree(root, ignore_errors=True)
    return problems


def summarize(rows):
    total = len(rows)
    passed = sum(1 for row in rows if row['passed'])
    return {'passed': passed, 'total': total, 'rate': round(passed / total, 4) if total else 0.0,
            'steps': sum(row['steps'] for row in rows), 'tokens': sum(row['tokens'] for row in rows),
            'seconds': round(sum(row['seconds'] for row in rows), 1),
            'out_tokens': sum(row.get('out_tokens') or 0 for row in rows),
            'model_seconds': round(sum(row.get('model_seconds') or 0 for row in rows), 2),
            'tps': speed(sum(row.get('out_tokens') or 0 for row in rows), sum(row.get('model_seconds') or 0 for row in rows)),
            'tps_estimated': any(row.get('tps_estimated') for row in rows),
            'calls': sum(row.get('calls') or 0 for row in rows), 'edits': sum(row.get('edits') or 0 for row in rows),
            'edit_misses': sum(row.get('edit_misses') or 0 for row in rows),
            'tool_errors': sum(row.get('tool_errors') or 0 for row in rows)}


def run_suite(tasks, *, profile, provider_factory, semaphore=None, learned_from=None, use_memory=True, repeat=1,
              max_turns=DEFAULT_MAX_TURNS, seconds=TASK_SECONDS, cancel=None, progress=None, keep=False):
    """Run every task `repeat` times, in order. progress(done, total, task, row_or_None) is called before and after."""
    cancel = cancel if cancel is not None else threading.Event()
    rows = []
    plan = [task for task in tasks for _ in range(max(1, int(repeat)))]
    for index, task in enumerate(plan):
        if cancel.is_set():
            break
        if progress is not None:
            progress(index, len(plan), task, None)
        try:
            row = run_task(task, profile=profile, provider_factory=provider_factory, semaphore=semaphore,
                           learned_from=learned_from, use_memory=use_memory, max_turns=max_turns, seconds=seconds,
                           cancel=cancel, keep=keep)
        except KeyboardInterrupt:          # Ctrl-C outside the agent (e.g. during a check): keep what finished
            cancel.set()
            break
        row['attempt'] = sum(1 for done in rows if done['id'] == task.id) + 1
        rows.append(row)
        if progress is not None:
            progress(index + 1, len(plan), task, row)
    return rows


def bench_dir(state_dir):
    return Path(state_dir) / 'bench'


def save_run(state_dir, record):
    folder = bench_dir(state_dir)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(record.get('started', time.time())))
    path = folder / (stamp + '.json')
    counter = 1
    while path.exists():
        counter += 1
        path = folder / (stamp + '-' + str(counter) + '.json')
    temporary = path.with_suffix('.part')
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding='utf-8')
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return path


def load_runs(state_dir):
    """Saved runs, oldest first: (path, record)."""
    folder = bench_dir(state_dir)
    if not folder.is_dir():
        return []
    runs = []
    for path in sorted(folder.glob('*.json')):
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get('schema_version') == SCHEMA_VERSION and isinstance(record.get('tasks'), list):
            runs.append((path, record))
    return runs


def previous_comparable(state_dir, record, exclude=None):
    """The newest earlier run sharing at least one task with this one (None when there is none)."""
    ids = {row['id'] for row in record['tasks']}
    for path, other in reversed(load_runs(state_dir)):
        if exclude is not None and Path(path) == Path(exclude):
            continue
        if other.get('started', 0) >= record.get('started', 0):
            continue
        if ids & {row['id'] for row in other['tasks']}:
            return other
    return None


def make_record(rows, *, profile, started, repeat, use_memory, cancelled=False, suite=''):
    from . import __version__
    return {'schema_version': SCHEMA_VERSION, 'version': __version__, 'suite': suite, 'started': started, 'finished': time.time(),
            'model': str(profile.model)[:120], 'endpoint': _endpoint(profile.base_url), 'repeat': repeat,
            'memory': bool(use_memory), 'cancelled': bool(cancelled), 'tasks': rows, 'summary': summarize(rows)}


def _endpoint(url):
    """Host of the endpoint only: no path, query or credentials in the saved record."""
    match = re.match(r'^[a-z]+://(?:[^@/]*@)?([^/?#]+)', str(url), re.I)
    return match.group(1)[:120] if match else ''


# ---------------------------------------------------------------------- the Russian report

def _seconds(value):
    value = int(round(value))
    if value < 60:
        return str(value) + ' с'
    if value < 3600:
        return str(value // 60) + ' мин ' + '%02d' % (value % 60) + ' с'
    return str(value // 3600) + ' ч ' + '%02d' % (value % 3600 // 60) + ' мин'


def tasks_word(count):
    """'1 задача', '3 задачи', '5 задач'."""
    tail = count % 100
    if 11 <= tail <= 14 or count % 10 in (0, 5, 6, 7, 8, 9):
        return str(count) + ' задач'
    return str(count) + (' задача' if count % 10 == 1 else ' задачи')


def _tokens(value):
    if value >= 10000:
        return str(round(value / 1000)) + ' тыс.'
    return str(value)


def _when(timestamp):
    return time.strftime('%d.%m %H:%M', time.localtime(timestamp or 0))


def per_task(rows):
    """{id: {'kind', 'passed', 'runs', 'steps', 'tokens', 'seconds', 'detail'}} merged over repeats, suite order."""
    merged = {}
    for row in rows:
        item = merged.setdefault(row['id'], {'kind': row.get('kind', ''), 'passed': 0, 'runs': 0, 'steps': 0,
                                             'tokens': 0, 'seconds': 0.0, 'detail': '', 'outcome': '',
                                             'out': 0, 'model_seconds': 0.0, 'estimated': False})
        item['runs'] += 1
        item['passed'] += 1 if row['passed'] else 0
        item['steps'] += row['steps']
        item['tokens'] += row['tokens']
        item['seconds'] += row['seconds']
        item['out'] += row.get('out_tokens') or 0
        item['model_seconds'] += row.get('model_seconds') or 0
        item['estimated'] = item['estimated'] or bool(row.get('tps_estimated'))
        if not row['passed'] and not item['detail']:
            item['detail'] = row.get('detail') or OUTCOME_LABELS.get(row.get('outcome'), '')
            item['outcome'] = row.get('outcome', '')
    return merged


def compare(record, previous):
    """Russian lines about the change against the previous run (empty without one)."""
    if previous is None:
        return []
    now, before = per_task(record['tasks']), per_task(previous['tasks'])
    common = [task_id for task_id in now if task_id in before]
    if not common:
        return []
    rate = lambda merged: sum(merged[t]['passed'] for t in common) / max(1, sum(merged[t]['runs'] for t in common))
    a, b = rate(before), rate(now)
    passed_before = sum(before[t]['passed'] for t in common)
    passed_now = sum(now[t]['passed'] for t in common)
    runs_before = sum(before[t]['runs'] for t in common)
    runs_now = sum(now[t]['runs'] for t in common)
    delta = round((b - a) * 100)
    lines = ['Сравнение с ' + _when(previous.get('started')) + ' (' + str(previous.get('model', '?')) + ', общих задач '
             + str(len(common)) + '): ' + str(passed_before) + '/' + str(runs_before) + ' → ' + str(passed_now) + '/'
             + str(runs_now) + ' (Δ ' + ('+' if delta > 0 else '') + str(delta) + ' п.п.)']
    fixed = [t for t in common if now[t]['passed'] == now[t]['runs'] and before[t]['passed'] < before[t]['runs']]
    broke = [t for t in common if now[t]['passed'] < now[t]['runs'] and before[t]['passed'] == before[t]['runs']]
    if fixed:
        lines.append('  стали проходить: ' + ', '.join(fixed))
    if broke:
        lines.append('  перестали проходить: ' + ', '.join(broke))
    steps = lambda merged, runs: sum(merged[t]['steps'] for t in common) / max(1, runs)
    seconds = lambda merged, runs: sum(merged[t]['seconds'] for t in common) / max(1, runs)
    lines.append('  в среднем на задачу: шагов ' + '%.1f' % steps(before, runs_before) + ' → ' + '%.1f' % steps(now, runs_now)
                 + ', время ' + _seconds(seconds(before, runs_before)) + ' → ' + _seconds(seconds(now, runs_now)))
    old_rows = [row for row in previous['tasks'] if row['id'] in common]
    new_rows = [row for row in record['tasks'] if row['id'] in common]
    if any('edits' in row for row in old_rows) and any('edits' in row for row in new_rows):
        miss = lambda rows: (sum(r.get('edit_misses') or 0 for r in rows), sum(r.get('edits') or 0 for r in rows))
        (m0, e0), (m1, e1) = miss(old_rows), miss(new_rows)
        if e0 and e1:
            lines.append('  правки мимо текста: ' + '%d%%' % round(100 * m0 / e0) + ' → ' + '%d%%' % round(100 * m1 / e1)
                         + ' · запросов к модели на задачу: ' + '%.1f' % (sum(r.get('calls') or 0 for r in old_rows) / len(old_rows))
                         + ' → ' + '%.1f' % (sum(r.get('calls') or 0 for r in new_rows) / len(new_rows)))
    rate_of = lambda merged: speed(sum(merged[t]['out'] for t in common), sum(merged[t]['model_seconds'] for t in common))
    if rate_of(before) and rate_of(now):
        lines.append('  скорость вывода: ' + _tps(rate_of(before)) + ' → ' + _tps(rate_of(now)) + ' ток/с')
    return lines


def quality_line(summary):
    """How cleanly the agent worked: model requests, edits that missed their place, tool errors."""
    edits, misses = summary.get('edits') or 0, summary.get('edit_misses') or 0
    total = max(1, summary.get('total') or 0)
    return ('Работа агента: запросов к модели ' + str(summary.get('calls') or 0) + ' (%.1f на задачу)' % ((summary.get('calls') or 0) / total)
            + ' · правок ' + str(edits) + (', не попали в текст ' + str(misses) + ' (%d%%)' % round(100 * misses / edits) if edits else '')
            + ' · ошибок инструментов ' + str(summary.get('tool_errors') or 0))


def _tps(value, estimated=False):
    if not value:
        return '—'
    return ('≈' if estimated else '') + ('%.0f' % value if value >= 100 else '%.1f' % value)


def table(record, previous=None):
    """The Russian summary table of a run."""
    summary = record['summary']
    merged = per_task(record['tasks'])
    repeat = record.get('repeat') or 1
    head = ('Бенчмарк [unicore] · ' + _when(record.get('started')) + ' · модель ' + str(record.get('model', '?'))
            + ' · задач: ' + str(len(merged)) + (' (' + SUITE_LABELS[record['suite']] + ')' if record.get('suite') in SUITE_LABELS else '')
            + (' × ' + str(repeat) if repeat > 1 else '')
            + ' · ' + ('с памятью и правилами агента' if record.get('memory') else 'без памяти агента'))
    lines = [head, '']
    width = max([len('Задача')] + [len(task_id) for task_id in merged])
    lines.append(' №  ' + 'Задача'.ljust(width) + '  ' + 'Вид'.ljust(12) + ' Итог  ' + 'Шагов'.rjust(5) + ' '
                 + 'Токенов'.rjust(8) + ' ' + 'Время'.rjust(10) + ' ' + 'ток/с'.rjust(7))
    for number, (task_id, item) in enumerate(merged.items(), 1):
        if item['runs'] > 1:
            mark = (str(item['passed']) + '/' + str(item['runs'])).ljust(5)
        else:
            mark = ('✓' if item['passed'] else '✗').ljust(5)
        runs = item['runs']
        lines.append(str(number).rjust(2) + '  ' + task_id.ljust(width) + '  ' + KIND_LABELS.get(item['kind'], item['kind']).ljust(12)
                     + ' ' + mark + ' ' + ('%.0f' % (item['steps'] / runs)).rjust(5) + ' '
                     + _tokens(int(item['tokens'] / runs)).rjust(8) + ' ' + _seconds(item['seconds'] / runs).rjust(10)
                     + ' ' + _tps(speed(item['out'], item['model_seconds']), item['estimated']).rjust(7))
        if item['passed'] < runs and item['detail']:
            lines.append('    ↳ ' + str(item['detail'])[:110])
    lines.append('')
    percent = round(summary['rate'] * 100)
    lines.append('Итого: ' + str(summary['passed']) + '/' + str(summary['total']) + ' (' + str(percent) + '%) · шагов '
                 + str(summary['steps']) + ' · токенов ' + _tokens(summary['tokens']) + ' · время ' + _seconds(summary['seconds'])
                 + (' · остановлено до конца' if record.get('cancelled') else ''))
    if summary.get('calls') is not None and 'edits' in summary:
        lines.append(quality_line(summary))
    if summary.get('tps'):
        lines.append('Скорость вывода модели: ' + _tps(summary['tps'], summary.get('tps_estimated')) + ' ток/с ('
                     + _tokens(summary.get('out_tokens') or 0) + ' токенов ответа за ' + _seconds(summary.get('model_seconds') or 0)
                     + ' ожидания модели, чтение запроса включено'
                     + ('; ≈ — сервер не сообщил число токенов, оценка по длине' if summary.get('tps_estimated') else '') + ')')
    lines += compare(record, previous)
    return '\n'.join(lines)


def list_text():
    lines = []
    for suite in ('hard', 'learn', 'easy'):
        lines.append('Задачи бенчмарка [unicore] · ' + SUITE_LABELS[suite] + ' (' + str(len(SUITES[suite])) + ')'
                     + (' — по умолчанию' if suite == DEFAULT_SUITE else '') + ':')
        for task in SUITES[suite]:
            lines.append('  ' + task.id.ljust(24) + KIND_LABELS.get(task.kind, task.kind).ljust(14) + task.title)
        lines.append('')
    lines.append('Обучение — две сессии: в первой человек говорит правило, во второй агент должен применить его сам; '
                 'сравнить с --no-memory.')
    lines.append('Набор: --suite hard|learn|easy|all. Подмножество: --tasks id1,id2 или вид (bugfix, feature, refactor, read, '
                 'multi, rule, data, perf).')
    return '\n'.join(lines)


def last_text(state_dir):
    runs = load_runs(state_dir)
    if not runs:
        return 'Бенчмарк ещё не запускался. /bench — запустить (или unicore bench в терминале).'
    path, record = runs[-1]
    return table(record, previous_comparable(state_dir, record, exclude=path)) + '\nФайл: ' + str(path)


# ---------------------------------------------------------------------- the command line

def add_parser(commands, common):
    bench = commands.add_parser('bench', parents=[common],
                                help='Local benchmark: built-in coding tasks in throwaway copies; never touches your project')
    bench.add_argument('--suite', choices=tuple(SUITES), default=DEFAULT_SUITE,
                       help='hard (default: where agents differ), easy (the quick sanity suite) or all')
    bench.add_argument('--tasks', help='Comma-separated task ids or kinds (default: the whole suite)')
    bench.add_argument('--validate', action='store_true',
                       help='Check the suite itself: fixtures must fail, reference solutions must pass (no model)')
    bench.add_argument('--repeat', type=int, default=1, help='Run each task N times')
    bench.add_argument('--list', action='store_true', help='List the tasks and exit (no model request)')
    bench.add_argument('--last', action='store_true', help='Show the last saved result (no model request)')
    bench.add_argument('--no-memory', action='store_true', help="Run without the agent's learned rules, skills and USER.md")
    bench.add_argument('--max-turns', type=int, default=DEFAULT_MAX_TURNS, help='Model turns per task')
    bench.add_argument('--task-timeout', type=float, default=TASK_SECONDS, help='Seconds per task')
    bench.add_argument('--json', action='store_true', help='Print the saved record as JSON instead of the table')
    bench.add_argument('--keep', action='store_true', help='Keep the temporary task folders (paths are printed)')
    return bench


def main(args, config_path, state_dir, *, provider_factory=None, out=None):
    out = out or sys.stdout
    if args.list:
        print(list_text(), file=out)
        return 0
    if args.last:
        print(last_text(state_dir), file=out)
        return 0
    if getattr(args, 'validate', False):
        tasks = select_tasks(args.tasks, getattr(args, 'suite', DEFAULT_SUITE))
        problems = validate(tasks)
        for task_id, problem in problems:
            print('✗ ' + task_id + ': ' + problem, file=out)
        print(('Набор исправен: ' if not problems else 'Проблем: ' + str(len(problems)) + ' из ') + tasks_word(len(tasks)), file=out)
        return 1 if problems else 0
    if args.repeat < 1 or args.repeat > 20 or args.max_turns < 1 or args.task_timeout <= 0:
        raise ValueError('--repeat 1..20, --max-turns ≥ 1, --task-timeout > 0')
    suite = getattr(args, 'suite', DEFAULT_SUITE)
    tasks = select_tasks(args.tasks, suite)
    from .config import load_profile
    if not Path(config_path).is_file():
        raise ValueError("No model profile. Run 'unicore config --base-url URL --model ID' first; use --config PATH.")
    profile = load_profile(config_path)
    if profile.api_key_env:
        from .keystore import load_into_env
        load_into_env(profile.api_key_env)        # a key set up in /models lives in the OS key store (keystore.py)
    if profile.api_key_env and not os.environ.get(profile.api_key_env):
        raise ValueError('Configured API key environment variable is missing: ' + profile.api_key_env)
    if provider_factory is None:
        from .provider import ChatCompletionsProvider
        provider_factory = ChatCompletionsProvider
    semaphore = threading.BoundedSemaphore(max(1, int(getattr(profile, 'slots', 1) or 1)))
    learned = Path(state_dir) if not args.no_memory else None
    print('Бенчмарк [unicore]: ' + tasks_word(len(tasks)) + (' × ' + str(args.repeat) if args.repeat > 1 else '')
          + ' · модель ' + str(profile.model) + ' · каждая во временной копии, ваш проект не затрагивается.', file=out)
    cancel = threading.Event()

    def progress(done, total, task, row):
        if row is None:
            print('[' + str(done + 1) + '/' + str(total) + '] ' + task.id + ' …', file=out, flush=True)
        else:
            print('      ' + ('✓' if row['passed'] else '✗ ' + str(row.get('detail') or OUTCOME_LABELS.get(row['outcome'], ''))[:90])
                  + ' · шагов ' + str(row['steps']) + ' · ' + _seconds(row['seconds'])
                  + (' · ' + _tps(row['tps'], row.get('tps_estimated')) + ' ток/с' if row.get('tps') else '')
                  + (' · папка ' + row['workdir'] if row.get('workdir') else ''), file=out, flush=True)
    started = time.time()
    try:
        rows = run_suite(tasks, profile=profile, provider_factory=provider_factory, semaphore=semaphore,
                         learned_from=learned, use_memory=not args.no_memory, repeat=args.repeat,
                         max_turns=args.max_turns, seconds=args.task_timeout, cancel=cancel, progress=progress,
                         keep=args.keep)
    except KeyboardInterrupt:
        cancel.set()
        rows = []
    interrupted = cancel.is_set()
    if not rows:
        print('Остановлено: ни одна задача не завершилась, результат не сохранён.', file=out)
        return 130 if interrupted else 1
    record = make_record(rows, profile=profile, started=started, repeat=args.repeat, use_memory=not args.no_memory,
                         cancelled=interrupted, suite=suite if not args.tasks else '')
    previous = previous_comparable(state_dir, record)
    path = save_run(state_dir, record)
    if args.json:
        print(json.dumps(record, ensure_ascii=False, indent=1), file=out)
    else:
        print('', file=out)
        print(table(record, previous), file=out)
        print('Результат: ' + str(path), file=out)
    return 0 if record['summary']['passed'] == record['summary']['total'] else 2
