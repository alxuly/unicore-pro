"""Measured learning: a new self-rule or skill is kept only if it does not make bench results worse.

When the background review (self_review.py) saves an operating rule (self_rules) or a skill (skill_manage), or when
the person asks with /self verify, the 3–5 bench tasks most related to the change (keyword overlap with the tasks'
tags, bench_tasks.py) run twice in throwaway copies (bench.py): once with the learned state of the backup taken just
before the change (self_backup.py) and once with the current state. If the pass rate drops, only the changed parts
(self/RULES.md, skills/<name>) are restored from that backup (SelfBackups.restore_parts; a backup of the current
state is taken first, so the rollback itself can be undone), and the reason is recorded in state/self/measure.jsonl.
A banner says what happened: «правило проверено: 4/4 → 4/4, оставлено» or «… 3/4 → 2/4, откатил».

It costs model calls (2 × tasks × several turns), so the automatic measurement is off by default:
/self measure on|off. The person's next message cancels a measurement in progress (the change stays and is kept as
pending; /self verify measures it later). The person's project is never touched; the live state is only read until a
rollback is decided.
"""
import json
import re
import time
from pathlib import Path

from .memory import _locked, _private_dir, _read, _write

MIN_TASKS = 3
MAX_TASKS = 5
DEFAULT_TASKS = 4
LOG_LINES = 200
FALLBACK = ('fix-off-by-one', 'add-fizzbuzz-tests', 'read-find-bug', 'rule-owner-header', 'multi-add-field')
MEASURED_TOOLS = ('self_rules', 'skill_manage')


class MeasuredLine(str):
    """A banner line of measured learning: the review shows it without its 'После ответа' prefix."""


# ---------------------------------------------------------------------- settings, pending changes, journal

def _base(state_dir):
    return Path(state_dir) / 'self'


def settings(state_dir):
    try:
        value = json.loads(_read(_base(state_dir) / 'measure.json', 65536) or '{}')
    except ValueError:
        value = {}
    if not isinstance(value, dict):
        value = {}
    pending = value.get('pending') if isinstance(value.get('pending'), list) else []
    return {'enabled': value.get('enabled') is True, 'pending': [str(item) for item in pending if isinstance(item, str)][-20:]}


def _save(state_dir, value):
    base = _private_dir(_base(state_dir))
    with _locked(base):
        _write(base / 'measure.json', json.dumps(value, ensure_ascii=False) + '\n')


def enabled(state_dir):
    return settings(state_dir)['enabled']


def set_enabled(state_dir, on):
    value = settings(state_dir)
    value['enabled'] = bool(on)
    _save(state_dir, value)


def add_pending(state_dir, backup_id):
    value = settings(state_dir)
    if backup_id not in value['pending']:
        value['pending'].append(backup_id)
    _save(state_dir, value)


def drop_pending(state_dir, backup_id):
    value = settings(state_dir)
    value['pending'] = [item for item in value['pending'] if item != backup_id]
    _save(state_dir, value)


def journal(state_dir):
    rows = []
    for line in _read(_base(state_dir) / 'measure.jsonl', 400000).splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _record(state_dir, row):
    base = _private_dir(_base(state_dir))
    with _locked(base):
        lines = _read(base / 'measure.jsonl', 400000).splitlines()[-(LOG_LINES - 1):]
        lines.append(json.dumps(row, ensure_ascii=False))
        _write(base / 'measure.jsonl', '\n'.join(lines) + '\n')


# ---------------------------------------------------------------------- what changed

def _files(folder):
    found = {}
    if folder.is_dir() and not folder.is_symlink():
        for path in sorted(folder.rglob('*')):
            if path.is_file() and not path.is_symlink() and not any(part.startswith('.') for part in path.relative_to(folder).parts):
                found[str(path.relative_to(folder))] = path.read_bytes()
    return found


def diff_parts(state_dir, saved):
    """Parts that differ between a backup's data folder and the live state: 'self/RULES.md', 'skills/<name>'."""
    state_dir, saved = Path(state_dir), Path(saved)
    parts = []
    read = lambda path: path.read_bytes() if path.is_file() and not path.is_symlink() else b''
    if read(saved / 'self' / 'RULES.md').strip() != read(state_dir / 'self' / 'RULES.md').strip():
        parts.append('self/RULES.md')
    names = set()
    for root in (saved / 'skills', state_dir / 'skills'):
        if root.is_dir() and not root.is_symlink():
            names |= {child.name for child in root.iterdir() if child.is_dir() and not child.name.startswith('.')}
    for name in sorted(names):
        if _files(saved / 'skills' / name) != _files(state_dir / 'skills' / name):
            parts.append('skills/' + name)
    return parts


def change_text(state_dir, saved, parts):
    """The words of the change (new rule lines, the changed skills' text): what the relevance is computed from."""
    texts = []
    if 'self/RULES.md' in parts:
        split = lambda path: [entry.strip() for entry in (_read(path, 20000) if path.is_file() else '').split('§') if entry.strip()]
        old = set(split(Path(saved) / 'self' / 'RULES.md'))
        texts += [entry for entry in split(Path(state_dir) / 'self' / 'RULES.md') if entry not in old] or list(old)
    for part in parts:
        if part.startswith('skills/'):
            for root in (Path(state_dir), Path(saved)):
                path = root / part / 'SKILL.md'
                if path.is_file():
                    texts.append(_read(path, 8000))
                    break
    return '\n'.join(texts)


def label(parts):
    skills = [part.split('/', 1)[1] for part in parts if part.startswith('skills/')]
    if parts == ['self/RULES.md']:
        return 'правило проверено'
    if len(parts) == 1 and skills:
        return 'скилл «' + skills[0] + '» проверен'
    return 'изменения проверены'


def related_tasks(text, count=DEFAULT_TASKS):
    """The bench tasks most related to the change: keyword overlap with the tasks' tags; topped up to MIN_TASKS."""
    from .bench_tasks import INDEX, TASKS
    lowered = str(text).casefold()
    words = set(re.findall(r'[\w-]+', lowered))
    scored = []
    for order, task in enumerate(TASKS):
        score = 0
        for tag in task.tags + (task.kind,):
            tag = tag.casefold()
            if ' ' in tag:
                score += 2 if tag in lowered else 0
            elif tag in words:
                score += 2
            elif len(tag) >= 4 and any(word.startswith(tag) for word in words):
                score += 1
        if score:
            scored.append((-score, order, task))
    chosen = [task for _, _, task in sorted(scored)][:max(MIN_TASKS, min(MAX_TASKS, count))]
    for task_id in FALLBACK:
        if len(chosen) >= MIN_TASKS:
            break
        if INDEX[task_id] not in chosen:
            chosen.append(INDEX[task_id])
    return chosen


# ---------------------------------------------------------------------- measuring one change

def _backups(state_dir, memory):
    from .self_backup import SelfBackups
    backups = getattr(memory, 'self_backups', None)
    return backups if backups is not None else SelfBackups(state_dir)


def measure(state_dir, backup_id, *, profile, provider_factory, semaphore=None, cancel=None, progress=None,
            memory=None, tasks=None, repeat=1, max_turns=None, seconds=None, apply=True):
    """Bench the change since backup_id: without it (the backup) and with it (live). Keep it unless the pass rate
    drops; otherwise restore the changed parts. Returns the journal row (with 'line' for the banner)."""
    import threading
    from . import bench
    state_dir = Path(state_dir)
    cancel = cancel if cancel is not None else threading.Event()
    backups = _backups(state_dir, memory)
    saved = backups.data_dir(backup_id)
    if saved is None:
        raise ValueError('Нет такого бэкапа: ' + str(backup_id))
    parts = diff_parts(state_dir, saved)
    row = {'t': int(time.time()), 'backup': backup_id, 'parts': parts}
    if not parts:
        row.update(decision='nothing', line='')
        return row
    chosen = list(tasks) if tasks else related_tasks(change_text(state_dir, saved, parts))
    row['tasks'] = [task.id for task in chosen]
    options = {'profile': profile, 'provider_factory': provider_factory, 'semaphore': semaphore, 'cancel': cancel,
               'repeat': repeat}
    if max_turns:
        options['max_turns'] = max_turns
    if seconds:
        options['seconds'] = seconds

    def phase(name):
        if progress is None:
            return None
        return lambda done, total, task, result: progress(name, done, total, task, result)
    without = bench.run_suite(chosen, learned_from=saved, progress=phase('без изменения'), **options)
    if cancel.is_set():
        row.update(decision='cancelled', line='')
        return row
    with_change = bench.run_suite(chosen, learned_from=state_dir, progress=phase('с изменением'), **options)
    if cancel.is_set():
        row.update(decision='cancelled', line='')
        return row
    a, b = bench.summarize(without), bench.summarize(with_change)
    keep = b['passed'] * a['total'] >= a['passed'] * b['total']
    score = str(a['passed']) + '/' + str(a['total']) + ' → ' + str(b['passed']) + '/' + str(b['total'])
    row.update(without=a, with_change=b, decision='kept' if keep else 'rolled_back',
               failed_with=[r['id'] for r in with_change if not r['passed']],
               failed_without=[r['id'] for r in without if not r['passed']])
    if not keep:
        row['reason'] = 'доля пройденных задач упала: ' + score
        if apply:
            row['way_back'] = revert(state_dir, backups, backup_id, parts, row['reason'], memory)
        else:
            row['decision'] = 'worse'
    row['line'] = label(parts) + ': ' + score + ', ' + {'kept': 'оставлено', 'rolled_back': 'откатил',
                                                       'worse': 'хуже (не откатывал)'}[row['decision']]
    _record(state_dir, {key: value for key, value in row.items() if key != 'line'})
    return row


def revert(state_dir, backups, backup_id, parts, reason, memory=None):
    """Restore the changed parts from the backup; keep the rules history consistent (/self undo)."""
    from .self_rules import SelfRules
    rules = getattr(memory, 'self_rules', None) or SelfRules(state_dir)
    current = _read(rules.path, 40000) if rules.path.is_file() else ''
    way_back = backups.restore_parts(backup_id, parts, reason='перед откатом по замеру')
    if 'self/RULES.md' in parts:
        restored = _read(rules.path, 40000) if rules.path.is_file() else ''
        newer = []                          # the history entries made since the backup: popped by one undo each
        for row in reversed(rules._stack(rules.history())):
            newer.append(row)
            if str(row.get('before', '')).strip() == restored.strip():
                break
        else:
            newer = newer[:1]
        _private_dir(rules.base)
        with _locked(rules.base):
            for index, _ in enumerate(newer or [None]):
                rules._record({'t': int(time.time()), 'action': 'undo', 'reason': 'откат по замеру (' + reason + ')',
                               'before': current if index == 0 else restored, 'after': restored})
    if memory is not None and way_back:
        memory.last_backup_id = way_back       # the banner's "/self rollback <id>" brings the change back
    return way_back


# ---------------------------------------------------------------------- the review's side and /self verify

def after_review(review, payload, cancel, notify=None):
    """Called in the review thread after it finished. Measures the review's rule / skill changes when switched on."""
    try:
        backups = [write.get('backup') for write in payload.get('writes', ())
                   if write.get('tool') in MEASURED_TOOLS and write.get('changed') and write.get('backup')]
        state_dir = review.state_dir
        if not backups or cancel.is_set() or not enabled(state_dir):
            return None
        backup_id = backups[0]                 # before the first measured write of this review
        add_pending(state_dir, backup_id)
        row = measure(state_dir, backup_id, profile=getattr(review, 'full_profile', review.profile),
                      provider_factory=review.provider_factory, semaphore=review.semaphore, cancel=cancel,
                      memory=review.memory)
        if row['decision'] != 'cancelled':
            drop_pending(state_dir, backup_id)
        if row.get('line') and notify is not None:
            notify(MeasuredLine(row['line']))
        try:
            review.store.event(review.session_id, 'memory.measure', {
                'schema_version': 1, 'backup': backup_id, 'decision': row['decision'], 'tasks': row.get('tasks', []),
                'without': row.get('without'), 'with': row.get('with_change')})
        except Exception:  # noqa: BLE001 - the store may be closing
            pass
        return row
    except Exception:  # noqa: BLE001 - measuring is a help; it never disturbs the session
        return None


def verify_target(state_dir, memory=None):
    """The backup id /self verify measures: the newest pending change, else the newest rule / skill change that is
    still in effect. None when there is nothing to measure."""
    backups = _backups(state_dir, memory)
    pending = settings(state_dir)['pending']
    known = {row['id']: row for row in backups.entries()}
    for backup_id in reversed(pending):
        if backup_id in known:
            return backup_id
        drop_pending(state_dir, backup_id)
    for row in reversed(list(known.values())):
        if row.get('tool') in MEASURED_TOOLS:
            saved = backups.data_dir(row['id'])
            if saved is not None and diff_parts(state_dir, saved):
                return row['id']
    return None


def status_text(state_dir):
    value = settings(state_dir)
    lines = ['Замер самообучения: ' + ('включён' if value['enabled'] else 'выключен')
             + ' — новое правило или скилл проверяется на 3–5 задачах бенчмарка до и после; при ухудшении откат.',
             'Стоит вызовов модели (2 × задачи × несколько ходов). /self measure on|off · /self verify — проверить сейчас.']
    if value['pending']:
        lines.append('Ждут проверки: ' + ', '.join(value['pending'][-5:]))
    rows = journal(state_dir)[-8:]
    if rows:
        lines += ['', 'Журнал замеров (новые внизу; ' + str(_base(state_dir) / 'measure.jsonl') + '):']
        words = {'kept': 'оставлено', 'rolled_back': 'откатил', 'worse': 'хуже', 'nothing': 'нечего', 'cancelled': 'прервано'}
        for row in rows:
            a, b = row.get('without') or {}, row.get('with_change') or {}
            score = (str(a.get('passed')) + '/' + str(a.get('total')) + ' → ' + str(b.get('passed')) + '/' + str(b.get('total'))) if a else ''
            lines.append('  ' + time.strftime('%d.%m %H:%M', time.localtime(row.get('t', 0))) + ' · ' + label(row.get('parts') or [])
                         + ' · ' + score + ' · ' + words.get(row.get('decision'), str(row.get('decision')))
                         + ' · задачи: ' + ', '.join(row.get('tasks') or []))
    return '\n'.join(lines)


def command(state_dir, argument):
    """'/self measure', '/self measure on|off'. Returns the line for the person."""
    word = argument[len('measure'):].strip()
    if word in ('on', 'off'):
        try:
            set_enabled(state_dir, word == 'on')
        except (OSError, ValueError) as exc:
            return 'Не изменено: ' + ' '.join(str(exc).split())[:200]
        return ('Замер самообучения включён: каждое новое правило или скилл из фонового разбора проверяется на задачах '
                'бенчмарка и откатывается, если результат хуже. Стоит вызовов модели.' if word == 'on' else
                'Замер самообучения выключен: правила и скиллы сохраняются без проверки (/self verify — проверить вручную).')
    if word:
        return '/self measure · /self measure on · /self measure off'
    return status_text(state_dir)
