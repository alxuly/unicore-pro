"""/rage and /ragegoal — everything the connected model can give (30.11).

/rage — a switch (settings.json 'rage', so it holds for every start until switched off):
- the answer may be as long as the model's window leaves room for (up to the /settings output cap), not the
  profile's everyday max_output; the request waits up to 10 minutes; reasoning models are asked for high effort;
  a refused request (HTTP 400: the server would not take that length) goes once more with the everyday limit;
- up to MAX_TURNS model turns per message instead of 20;
- a request-only note asks for the work of a strict senior: plan, read fully, run the checks, review the own
  diff, no stubs, say what was verified. The saved history never changes.
Permissions are NOT touched: YOLO/YOLO+ stay the person's choice.

/ragegoal <task> — the most out of the agent for one goal:
1. the agent first asks the clarifying questions it needs (no work yet);
2. the person answers (or just «ок» — the defaults it proposed);
3. the agent works in rage mode; after every stretch of work a strict check asks: «is the goal achieved exactly as
   the person asked?» — the agent checks the result for real (tests, files) and ends with «ДОСТИГНУТА: да» or
   «ДОСТИГНУТА: нет — what is left»;
4. «нет» → it goes on with what is left; «да» → done. It pauses (and asks the person) when the same thing is left
   three checks in a row, after MAX_ROUNDS rounds, on an error or on /stop. /ragegoal — status; /ragegoal continue —
   resume; /ragegoal stop — end.
"""
from __future__ import annotations

import re
import threading

MAX_TURNS = 120
MAX_ROUNDS = 40
STALL = 3
TIMEOUT = 600.0
MARGIN = 2048                 # tokens kept free between the prompt and the answer

NOTE = """# RAGE MODE — the person asked for the very best this model can do
- Before acting: restate the goal in one line, list what could go wrong, plan the steps.
- Read every file you change in full, and the code that calls it. Never guess an API: open it.
- After every change run the checks that exist (tests, build, type check, linters), read their output, fix until
  clean. Add or update tests for what you changed.
- Before you say "done", review your own diff line by line as a strict senior reviewer: edge cases, error paths,
  names, dead code, security. Fix what you find.
- No stubs, no TODOs, no "left as an exercise", no silently skipped parts. If something cannot be done or
  verified, say exactly what and why.
- Prefer the complete, correct solution over the quick one; keep going until it is really finished.
- End with: what was done, how it was verified (commands and their results), what is left."""

SHOWN_ASK = 'RAGEGOAL · агент задаёт уточняющие вопросы'
SHOWN_CHECK = 'RAGEGOAL · проверка: цель достигнута так, как просили?'
SHOWN_GO = 'RAGEGOAL · работа продолжается: '

ASK = """RAGEGOAL. The person's goal:
<<<
{task}
>>>
Before ANY work: ask the clarifying questions you need to do this exactly the way the person wants — requirements,
scope, constraints, what "done" means, how to check it. You may read files of the project to ask better questions.
Do NOT change files and do NOT run commands that change anything now.
Write the questions as a numbered list (at most 7), each with your proposed default in [brackets], in the person's
language. If nothing is unclear, write «Вопросов нет», your plan, and what you will consider "done"."""

WORK = """RAGEGOAL — work until the goal is achieved exactly as the person asked.
Goal:
<<<
{task}
>>>
The person's answers to your questions (if they just agreed, take your proposed defaults):
<<<
{answers}
>>>
Now do the whole job, in rage mode. Do not stop at a partial result; verify as you go."""

GO_ON = """RAGEGOAL — the check said the goal is NOT achieved yet. What is left:
<<<
{left}
>>>
{guidance}Continue the work until all of it is done, then verify. Do not repeat what is already done. Before you end
the turn, show the evidence: the output of the commands and tests you ran, the parts of the files you changed."""

CHECK = """RAGEGOAL — strict check. The goal, exactly as the person asked:
<<<
{task}
>>>
The person's answers:
<<<
{answers}
>>>
Check for real whether the goal is achieved EXACTLY as asked: go through every requirement one by one; run the
tests / build / the program; open the changed files. Do not fix anything in this answer — only check.
Only evidence counts: tool results, command output and file contents in this conversation and in this check. That the
assistant said it is done is not evidence. When in doubt — "нет".
Be strict: anything missing, broken, unverified or done differently from what was asked means "нет".
The very last line must be exactly one of:
ДОСТИГНУТА: да
ДОСТИГНУТА: нет — <what is left, concretely>"""

_VERDICT = re.compile(r'ДОСТИГНУТА\s*[:：]\s*\**\s*(да|нет)\b[\s\-—–:]*([^\n]*)', re.IGNORECASE)
_goal_on = threading.Event()


# ---------------------------------------------------------------- /rage

def setting() -> bool:
    from . import runtime_settings
    return bool(runtime_settings.get('rage'))


def is_on() -> bool:
    return setting() or _goal_on.is_set()


def output_for(profile, everyday: int, request_bytes: int) -> int:
    """The answer limit of one request: what the window leaves after the prompt, up to the /settings cap."""
    if not is_on():
        return everyday
    from . import runtime_settings
    cap = int(runtime_settings.get('output_cap') or 32768)
    window = getattr(profile, 'context_window', None)
    if type(window) is not int or window <= 0:
        return max(everyday, min(cap, everyday * 4))
    room = window - request_bytes // 3 - MARGIN          # a byte-based estimate that errs on the long side
    return max(everyday, min(cap, room))


def timeout_for(everyday: float) -> float:
    return max(everyday, TIMEOUT) if is_on() else everyday


def reasoning(profile) -> dict:
    """Extra request fields for models known to take a reasoning effort (unknown fields can be refused)."""
    if not is_on():
        return {}
    from urllib.parse import urlsplit
    model = str(getattr(profile, 'model', '')).lower()
    host = urlsplit(getattr(profile, 'base_url', '') or '').hostname or ''
    if 'gpt-oss' in model or (host == 'api.openai.com' and model.startswith(('o1', 'o3', 'o4', 'gpt-5'))):
        return {'reasoning_effort': 'high'}
    return {}


def note(_profile=None):
    return NOTE if is_on() else None


def max_turns(everyday: int) -> int:
    return max(everyday, MAX_TURNS) if is_on() else everyday


def command(tui, arguments: str) -> bool:
    from . import runtime_settings
    word = (arguments or '').strip().lower()
    if word in ('', 'toggle'):
        target = not setting()
    elif word in ('on', 'вкл', '1'):
        target = True
    elif word in ('off', 'выкл', '0'):
        target = False
    else:
        tui.notice('/rage — включить или выключить; /rage on · /rage off.')
        return False
    try:
        runtime_settings.set_value('rage', target)
    except (ValueError, OSError) as exc:
        tui.notice('RAGE не переключён: ' + str(exc))
        return False
    if target:
        tui.notice('RAGE включён: максимальная длина ответа (до ' + str(runtime_settings.get('output_cap')) + ' токенов, '
                   '/settings), ожидание до 10 минут, до ' + str(MAX_TURNS) + ' шагов на сообщение, высокое усилие '
                   'рассуждений, где модель его понимает, и строгий режим работы: план, полное чтение, проверки, '
                   'ревью своих правок. Разрешения не меняются. /rage — выключить.')
    else:
        tui.notice('RAGE выключен: обычные лимиты.' + (' RAGEGOAL продолжает работать в нём до конца цели.'
                                                    if _goal_on.is_set() else ''))
    tui.app.invalidate()
    return True


# ---------------------------------------------------------------- /ragegoal

class Goal:
    def __init__(self, task: str):
        self.task = task.strip()
        self.answers = ''
        self.stage = 'ask'          # ask → answers → work ⇄ check → done | paused
        self.round = 0
        self.left = ''
        self.lefts: list[str] = []
        self.guidance = ''
        self.expect = None          # the kind of turn the goal itself sent and waits for

    def label(self) -> str:
        if self.stage == 'answers':
            return 'RAGEGOAL · ждёт ответов'
        if self.stage == 'paused':
            return 'RAGEGOAL · пауза'
        if self.stage == 'done':
            return 'RAGEGOAL · цель достигнута'
        return 'RAGEGOAL · круг ' + str(max(self.round, 1))


def goal(tui):
    return getattr(tui, 'ragegoal', None)


def verdict(text: str):
    """(True|False|None, what is left) from the last «ДОСТИГНУТА: …» line."""
    found = list(_VERDICT.finditer(str(text or '')))
    if not found:
        return None, ''
    last = found[-1]
    return last.group(1).lower() == 'да', last.group(2).strip()


def _same(a: str, b: str) -> bool:
    norm = lambda s: ' '.join(re.sub(r'[^\w\s]', ' ', s.lower()).split())[:120]
    return bool(a) and norm(a) == norm(b)


def _send(tui, prompt: str, shown: str, expect: str) -> bool:
    g = goal(tui)
    if g is None or tui.state.busy or tui.state.closing:
        return False
    g.expect = expect
    tui._submit_shown_as = shown
    if not tui.submit(prompt):
        g.expect = None
        pause(tui, 'задача не отправилась')
        return False
    return True


def goal_command(tui, arguments: str) -> bool:
    text = (arguments or '').strip()
    g = goal(tui)
    word = text.lower()
    if word in ('', 'status'):
        if g is None:
            tui.notice('/ragegoal задача — агент сначала задаст уточняющие вопросы, потом будет работать, пока строгая '
                       'проверка «цель достигнута так, как просили?» не ответит «да». /ragegoal stop — закончить.')
        else:
            tui.notice(g.label() + '. Цель: ' + g.task[:300] + ('\nОсталось: ' + g.left[:300] if g.left else ''))
        return True
    if word == 'stop':
        if g is None:
            tui.notice('RAGEGOAL не запущен.')
            return True
        finish(tui, 'остановлен вами')
        return True
    if word in ('continue', 'продолжить', 'дальше'):
        if g is None or g.stage not in ('paused',):
            tui.notice('Продолжать нечего: ' + (g.label() if g else 'RAGEGOAL не запущен') + '.')
            return True
        _goal_on.set()
        g.stage, g.lefts = 'work', []
        return _send(tui, GO_ON.format(left=g.left or 'проверь и доделай', guidance=''),
                     SHOWN_GO + (g.left[:80] or 'продолжение'), 'work')
    if g is not None and g.stage not in ('done',):
        tui.notice('RAGEGOAL уже идёт (' + g.label() + '). /ragegoal stop — закончить его.')
        return False
    if tui.state.busy:
        tui.notice('Дождитесь конца ответа или /stop, потом /ragegoal.')
        return False
    tui.ragegoal = Goal(text)
    _goal_on.set()
    tui.notice('RAGEGOAL: сначала агент задаст уточняющие вопросы. Ответьте одним сообщением (или «ок» — его варианты по '
               'умолчанию). Дальше он работает в режиме RAGE, пока строгая проверка не скажет «цель достигнута». '
               'Чтобы он работал без остановок на вопросы о правках и командах, включите YOLO+ (Shift+Tab).')
    return _send(tui, ASK.format(task=tui.ragegoal.task), SHOWN_ASK, 'ask')


def rewrite(tui, value: str, request: str) -> str:
    """The person's own message while a goal waits for them: their answers, or guidance after a pause."""
    g = goal(tui)
    if g is None:
        return request
    if g.stage == 'answers':
        g.answers = value.strip()
        g.stage, g.round, g.expect = 'work', 1, 'work'
        return WORK.format(task=g.task, answers=g.answers)
    if g.stage == 'paused':
        _goal_on.set()
        g.guidance = value.strip()
        g.stage, g.lefts, g.expect = 'work', [], 'work'
        return GO_ON.format(left=g.left or 'проверь и доделай', guidance='The person adds:\n<<<\n' + g.guidance + '\n>>>\n')
    g.expect = 'person'             # their own message in the middle: after it, the goal checks again
    return request


def after_turn(tui, result, error, limited, stopped) -> None:
    """Called when any turn has finished; decides the goal's next step (a little later, when the interface is idle)."""
    g = goal(tui)
    if g is None or g.stage in ('done', 'paused', 'answers'):
        return
    expect, g.expect = g.expect, None
    if stopped:
        pause(tui, 'остановлено вами — /ragegoal continue продолжит')
        return
    if error and not limited:
        pause(tui, 'ошибка: ' + str(error)[:200] + ' — /ragegoal continue продолжит')
        return

    def step():
        if goal(tui) is not g or tui.state.busy or tui.state.closing:
            return                      # something else is running (the person, a resend); its end calls us again
        if tui.editor.text.strip() in ('продолжай', 'продолжить', 'continue'):
            tui.editor.text = ''        # the turn-limit notice put «продолжай» in the input: the goal continues itself
        if expect == 'person' and g.stage == 'check':
            g.stage = 'work'            # their message came between: the check runs again on the newest state
        if expect == 'ask':
            g.stage = 'answers'
            tui.notice('RAGEGOAL: ответьте на вопросы одним сообщением (или «ок» — варианты агента по умолчанию).')
            return
        if limited:
            _send(tui, GO_ON.format(left=g.left or 'continue where you stopped', guidance=''),
                  SHOWN_GO + 'после лимита шагов', 'work')
            return
        if expect in ('work', 'person', None) and g.stage == 'work':
            g.stage = 'check'
            _send(tui, CHECK.format(task=g.task, answers=g.answers or '—'), SHOWN_CHECK, 'check')
            return
        if expect == 'check' or g.stage == 'check':
            done, left = verdict(result if isinstance(result, str) else '')
            if done:
                finish(tui, 'цель достигнута (кругов: ' + str(g.round) + ')')
                return
            left = left or ('проверка не дала вердикта «ДОСТИГНУТА: да/нет»' if done is None else 'не названо')
            g.left = left
            g.lefts.append(left)
            if len(g.lefts) >= STALL and all(_same(left, x) for x in g.lefts[-STALL:]):
                pause(tui, str(STALL) + ' проверки подряд упираются в одно и то же: «' + left[:200] + '». '
                           'Напишите подсказку — она уйдёт агенту, и работа продолжится; /ragegoal stop — закончить')
                return
            if g.round >= MAX_ROUNDS:
                pause(tui, str(MAX_ROUNDS) + ' кругов без «да». Осталось: «' + left[:200] + '». /ragegoal continue — '
                           'ещё круги, подсказка сообщением — тоже продолжит')
                g.round = 0
                return
            g.round += 1
            g.stage = 'work'
            _send(tui, GO_ON.format(left=left, guidance=''), SHOWN_GO + left[:80], 'work')

    try:
        tui.loop.call_later(0.8, step)
    except Exception:  # noqa: BLE001 - no loop (plain runs): nothing to drive
        pass


def pause(tui, why: str) -> None:
    g = goal(tui)
    if g is None:
        return
    g.stage = 'paused'
    _goal_on.clear()
    tui.notice('RAGEGOAL на паузе: ' + why + '.')
    tui.app.invalidate()


def finish(tui, why: str) -> None:
    g = goal(tui)
    if g is None:
        return
    g.stage = 'done'
    _goal_on.clear()
    tui.ragegoal = None
    tui.notice('RAGEGOAL: ' + why + '.' + ('' if setting() else ' Режим RAGE выключен вместе с целью.'))
    tui.app.invalidate()


def badge(tui):
    """The footer pill: RAGE, or where the goal is."""
    g = goal(tui)
    if g is not None:
        return ' ' + g.label() + ' '
    return ' RAGE ' if setting() else None
