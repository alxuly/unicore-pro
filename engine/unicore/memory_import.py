"""Explicit transfer of durable facts from CLAUDE.md / AGENTS.md / Hermes memory into [unicore]'s memory.

Nothing is imported automatically: the interface shows the candidates, the person ticks each one, and every
chosen entry goes through AgentMemory.change (entry/store limits, duplicate check, secret and
instruction-override scanner). Source files are only read (bounded, regular files, no links).
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re

from .context_import import _sanitize
from .memory import ENTRY_LIMIT, MemoryRefusal, UNCHANGED_NOTE, scan
from .native_sessions import NativeImportError, _open_regular, roots

READ_LIMIT = 256 * 1024
MAX_CANDIDATES = 120
TARGETS = {'user': 'личное', 'project': 'проект'}


@dataclass(frozen=True)
class Candidate:
    key: str
    origin: str          # short source label shown in the checklist
    path: str
    target: str          # 'user' | 'project'
    text: str
    checked: bool        # default tick
    note: str = ''       # why it is not ticked by default

    @property
    def shown(self):
        """Display text: secrets redacted (best effort), so a refused key never reaches the screen or transcript."""
        return shown(self.text)


def shown(text):
    return _sanitize(text)[0]


def _read_text(path):
    try:
        fd, _ = _open_regular(path, READ_LIMIT)
    except NativeImportError:
        return None
    try:
        data = os.read(fd, READ_LIMIT + 1)
    finally:
        os.close(fd)
    return data.decode('utf-8', 'replace')


_BULLET = re.compile(r'^\s*(?:[-*+]|\d{1,3}[.)])\s+(.*\S)\s*$')
_HEADING = re.compile(r'^\s*#{1,6}\s+(.*\S)\s*$')


def _plain(text):
    text = re.sub(r'\*\*(.+?)\*\*|__(.+?)__', lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    return ' '.join(text.split())


def distill_markdown(text):
    """Durable one-line facts of a guidance file: list items (with their heading as context) and short
    standalone lines. Code blocks, headings alone, tables and long paragraphs are left out."""
    facts, heading, fence, paragraph = [], '', False, []

    def flush():
        if len(paragraph) == 1:
            line = _plain(paragraph[0])
            if 12 <= len(line) <= ENTRY_LIMIT and not line.endswith(':'):
                facts.append(line)
        paragraph.clear()
    for raw in text.splitlines():
        if raw.strip().startswith(('```', '~~~')):
            fence = not fence
            flush()
            continue
        if fence:
            continue
        match = _HEADING.match(raw)
        if match:
            flush()
            heading = _plain(match.group(1)).rstrip(':')
            continue
        match = _BULLET.match(raw)
        if match:
            flush()
            item = _plain(match.group(1))
            if len(item) >= 6:
                with_context = (heading + ': ' + item) if heading and len(heading) <= 40 else item
                facts.append(with_context if len(with_context) <= ENTRY_LIMIT else item)
            continue
        if not raw.strip() or raw.lstrip().startswith(('|', '>', '<!--')):
            flush()
            continue
        if raw.startswith((' ', '\t')) and facts and not paragraph:
            continue                     # continuation of a list item: keep the item short
        paragraph.append(raw)
    flush()
    seen, result = set(), []
    for fact in facts:
        if fact.casefold() not in seen:
            seen.add(fact.casefold())
            result.append(fact)
    return result


def hermes_entries(text):
    """Hermes memory files keep one entry per '§'-separated block."""
    return [' '.join(entry.split()) for entry in text.split('§') if entry.strip()]


def _host_folder(state):
    ""
    from .native_sessions import _ReadOnlyDB
    path = state / 'sessions.sqlite3'
    if not path.is_file() or path.is_symlink():
        return ''
    try:
        with _ReadOnlyDB(str(path)) as db:
            row = db.db.execute('SELECT root FROM v2_sessions WHERE parent_id IS NULL ORDER BY updated_at DESC LIMIT 1').fetchone()
        return str(row[0]) if row and row[0] else ''
    except Exception:  # noqa: BLE001 - a label only
        return ''


def host_plan(base, project):
    ""
    import hashlib
    from .native_sessions import host_states
    mine = hashlib.sha256(str(project).encode('utf-8')).hexdigest()[:16]
    plan, seen = [], set()
    for state in host_states(base)[:40]:
        user = state / 'memory' / 'USER.md'
        if user.is_file() and not user.is_symlink():
            plan.append(('HOST · о вас (USER.md)', user, 'user', 'hermes', True, ''))
        folder = _host_folder(state)
        projects = state / 'memory' / 'projects'
        try:
            keys = sorted(child.name for child in projects.iterdir() if child.is_dir() and not child.is_symlink())
        except OSError:
            keys = []
        for key in keys:
            path = projects / key / 'MEMORY.md'
            if key in seen or not path.is_file() or path.is_symlink():
                continue
            seen.add(key)
            name = Path(folder).name if folder else key[:8]
            label = 'HOST · проект ' + (name + (' (эта папка)' if key == mine else ''))
            plan.append((label, path, 'project', 'hermes', True, ''))
    return plan


def collect(project, memory, env=None):
    """(candidates, sources) — sources: (label, path, state) for the dialog footer."""
    places = roots(env)
    project = Path(project)
    existing = {target: {e.casefold() for e in memory.entries(target)} for target in ('user', 'project')}
    plan = []
    for name in ('CLAUDE.md', 'AGENTS.md'):
        plan.append(('Проект · ' + name, project / name, 'project', 'markdown', False,
                     'файл уже читается каждую сессию'))
    plan.append(('Claude Code · личный CLAUDE.md', places['claude-code'] / 'CLAUDE.md', 'user', 'markdown', True, ''))
    plan.append(('Hermes · USER.md', places['hermes'] / 'memories' / 'USER.md', 'user', 'hermes', True, ''))
    plan.append(('Hermes · MEMORY.md', places['hermes'] / 'memories' / 'MEMORY.md', 'project', 'hermes', True, ''))
    plan += host_plan(places['host'], project)
    candidates, sources = [], []
    if not any(label.startswith('HOST') for label, *_ in plan):
        sources.append(('HOST [unicore]', str(places['host']), 'память не найдена (агент там ничего не запоминал?)'))
    for label, path, target, kind, default, why in plan:
        if not path.is_file():
            sources.append((label, str(path), 'нет файла'))
            continue
        text = _read_text(path)
        if text is None:
            sources.append((label, str(path), 'не читается (ссылка, не файл или больше 256 KiB)'))
            continue
        items = hermes_entries(text) if kind == 'hermes' else distill_markdown(text)
        sources.append((label, str(path), 'кандидатов: ' + str(len(items))))
        for index, item in enumerate(items):
            if len(candidates) >= MAX_CANDIDATES:
                break
            note, checked = why, default
            if len(item) > ENTRY_LIMIT:
                note, checked = 'длиннее {} символов — не поместится'.format(ENTRY_LIMIT), False
            elif item.casefold() in existing[target]:
                note, checked = 'уже в памяти', False
            elif any(c.target == target and c.text.casefold() == item.casefold() for c in candidates):
                continue
            elif scan(' '.join(item.split()), multiline=False) or _sanitize(item)[1]:
                note, checked = 'похоже на секрет или подмену инструкций — будет отклонено', False
            candidates.append(Candidate(str(path) + '#' + str(index), label, str(path), target, item, checked, note))
    return candidates, sources


def apply(memory, chosen):
    """Add the chosen (target, text) pairs through the memory API. Returns a report dict."""
    report = {'saved': [], 'duplicate': [], 'too_long': [], 'refused': [], 'full': [], 'error': []}
    for target, text in chosen:
        try:
            result = memory.change({'target': target, 'action': 'add', 'content': text})
        except MemoryRefusal as exc:
            bucket = {'too_long': 'too_long', 'refused': 'refused', 'memory_full': 'full'}.get(exc.code, 'error')
            report[bucket].append((target, text, str(exc).replace('Not saved: ', '')))
            continue
        except OSError as exc:
            report['error'].append((target, text, str(exc)))
            continue
        if result.get('note') == UNCHANGED_NOTE:
            report['duplicate'].append((target, text, ''))
        else:
            report['saved'].append((target, text, ''))
    report['usage'] = {target: '{}/{}'.format(memory.usage(target), memory.limits[target]) for target in ('user', 'project')}
    return report


def report_text(report):
    def short(text):
        text = ' '.join(shown(text).split())
        return text if len(text) <= 70 else text[:69] + '…'
    lines = ['Перенос в память: сохранено {}, пропущено {}.'.format(
        len(report['saved']), sum(len(report[k]) for k in ('duplicate', 'too_long', 'refused', 'full', 'error')))]
    for key, label in (('saved', 'Сохранено'), ('duplicate', 'Уже было'), ('too_long', 'Слишком длинно'),
                       ('refused', 'Отклонено проверкой'), ('full', 'Нет места'), ('error', 'Ошибка')):
        for target, text, reason in report[key]:
            lines.append('  {} [{}]: {}{}'.format(label, TARGETS[target], short(text),
                                                 (' — ' + short(reason)) if key == 'refused' and reason else ''))
    usage = report['usage']
    lines.append('Занято: личное {} · проект {}. Записи попадут в память агента со следующей сессии.'.format(
        usage['user'], usage['project']))
    return '\n'.join(lines)
