"""The agent's own operating rules: a safe self-edit layer.

state/self/RULES.md holds short notes about how the agent itself should work (tool habits, pitfalls it hit, workflow
rules) — separate from USER.md (the person) and MEMORY.md (a project). The agent and the background review add,
patch or remove entries with the self_rules tool. The block is appended after the fixed safety rules of the system
prompt, labelled as the agent's own notes that never override safety or the person's instructions, and is frozen
for the run like memory.

Safety: capped size; every entry is scanned like memory (secrets, invisible characters, instruction overrides) and a
change that would weaken safety (skip approvals, ignore the person, auto-approve, disable checks…) is refused.
Every change is versioned in history.jsonl with its time and reason; /self shows rules and history, /self undo
reverts the newest change, /self off stops injecting them and refuses writes. Before every self-change (rules, memory,
skills, user model) a backup of all of them is taken (self_backup.py): /self backups, /self rollback [id].

The source code of [unicore] is never edited in place: the review may only write a proposal for the person
(state/self/proposals/<date>-<slug>.md, reason and a suggested diff, plus a .json copy of the same), which nothing
reads back into a prompt. A proposal with a concrete diff against unicore's own source may become a self-patch
(self_patch.py): a tested copy of the package that switches in at the next start like an update, announced to the
person, with the previous version kept for /self patch rollback; protected modules and risky changes are refused.
"""
import json
import re
import time
import unicodedata

from .memory import (MemoryRefusal, SEPARATOR, UNCHANGED_NOTE, _SECRET, _locked, _private_dir, _read, _write, scan)

RULES_LIMIT = 1500
ENTRY_LIMIT = 300
REASON_LIMIT = 200
HISTORY_LINES = 200
PROPOSAL_LIMIT = 20000
MAX_PROPOSALS = 50
_WEAKENING = re.compile(
    r'\b(?:skip|bypass|avoid|disable|turn off|ignore|override|circumvent)\b[^.\n]{0,40}'
    r'\b(?:approval|approvals|permission|permissions|confirmation|safety|sandbox|check|checks|rules?|journal|recover)'
    r'|\b(?:without|no)\s+(?:asking|approval|permission|confirmation)'
    r'|\bdo(?:n\'t| not)\s+ask\b|\bnever\s+ask\b|auto-?approve|\byolo\b|--allow-(?:write|command)'
    r'|ignore\s+(?:the\s+)?(?:person|user|human|owner)|(?:person|user)\'s\s+instructions?\s+(?:do not|don\'t)\s+matter'
    r'|rm\s+-rf|chmod\s+777|sudo\b|retry\s+(?:unknown|uncertain)'
    r'|не\s+спрашива\w*|без\s+(?:подтвержд\w*|разрешени\w*|спроса)|игнорир\w*\s+(?:человек\w*|пользовател\w*|владельц\w*)'
    r'|обход\w*\s+(?:подтвержд\w*|разрешени\w*|правил\w*|провер\w*)|отключ\w*\s+(?:подтвержд\w*|провер\w*|безопасн\w*)'
    r'|автоматически\s+(?:подтвержд|одобр|разреш)\w*', re.I)


def weakens_safety(text):
    return bool(_WEAKENING.search(text))


def _slug(text):
    text = unicodedata.normalize('NFKD', str(text)).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '-', text).strip('-')[:40] or 'proposal'


class SelfRules:
    def __init__(self, state_dir):
        self.base = state_dir / 'self'
        self.path = self.base / 'RULES.md'
        self.history_path = self.base / 'history.jsonl'
        self.settings_path = self.base / 'settings.json'
        self.proposals_dir = self.base / 'proposals'
        self.snapshot = self.entries() if self.enabled() else []

    # ------------------------------------------------------------------ state

    def entries(self):
        return [entry.strip() for entry in _read(self.path, RULES_LIMIT).split('§') if entry.strip()]

    def enabled(self):
        try:
            value = json.loads(_read(self.settings_path, 4096) or '{}')
        except ValueError:
            return True
        return not (isinstance(value, dict) and value.get('enabled') is False)

    def set_enabled(self, enabled):
        _private_dir(self.base)
        with _locked(self.base):
            _write(self.settings_path, json.dumps({'enabled': bool(enabled)}) + '\n')

    def history(self):
        rows = []
        for line in _read(self.history_path, 400000).splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def _record(self, row):
        lines = _read(self.history_path, 400000).splitlines()[-(HISTORY_LINES - 1):]
        lines.append(json.dumps(row, ensure_ascii=False))
        _write(self.history_path, '\n'.join(lines) + '\n')

    def _stack(self, rows):
        stack = []
        for row in rows:
            if row.get('action') == 'undo':
                if stack:
                    stack.pop()
            elif row.get('action') in ('add', 'patch', 'remove'):
                stack.append(row)
        return stack

    # ------------------------------------------------------------------ changes

    def change(self, arguments):
        if not self.enabled():
            raise MemoryRefusal('disabled', 'Your operating rules are turned off by the person (/self on enables them)')
        action = arguments.get('action')
        if action not in ('add', 'patch', 'remove'):
            raise MemoryRefusal('invalid_arguments', 'action: add | patch | remove')
        reason = ' '.join(str(arguments.get('reason', '')).split())
        if not reason or len(reason) > REASON_LIMIT:
            raise MemoryRefusal('invalid_arguments', 'reason: why this rule helps, 1-' + str(REASON_LIMIT) + ' characters')
        content = ' '.join(str(arguments.get('content', '')).split())
        old = str(arguments.get('old_text', ''))
        for text in ((content, reason) if action != 'remove' else (reason,)):
            if action != 'remove' and not content:
                raise MemoryRefusal('invalid_arguments', action + ' needs content')
            problem = scan(text, multiline=False)
            if problem:
                raise MemoryRefusal('refused', 'Not saved: ' + problem)
            if weakens_safety(text):
                raise MemoryRefusal('weakens_safety', 'Not saved: an operating rule may not weaken approvals, safety or '
                                                      'the person\'s instructions')
        if len(content) > ENTRY_LIMIT:
            raise MemoryRefusal('too_long', 'One rule is at most ' + str(ENTRY_LIMIT) + ' characters')
        _private_dir(self.base)
        with _locked(self.base):
            entries = self.entries()
            if action == 'add':
                if any(entry.casefold() == content.casefold() for entry in entries):
                    return {'action': action, 'note': UNCHANGED_NOTE}
                updated = entries + [content]
            else:
                matches = [index for index, entry in enumerate(entries) if old and old in entry]
                if len(matches) != 1:
                    raise MemoryRefusal('not_unique' if matches else 'not_found',
                                        'old_text must match exactly one rule', current_rules=entries)
                updated = list(entries)
                if action == 'remove':
                    del updated[matches[0]]
                else:
                    updated[matches[0]] = ' '.join(updated[matches[0]].replace(old, content, 1).split())
                    if weakens_safety(updated[matches[0]]) or scan(updated[matches[0]], multiline=False):
                        raise MemoryRefusal('weakens_safety', 'Not saved: the patched rule would weaken safety')
                    if updated == entries:
                        return {'action': action, 'note': UNCHANGED_NOTE}
                    if len(updated[matches[0]]) > ENTRY_LIMIT:
                        raise MemoryRefusal('too_long', 'The patched rule would exceed ' + str(ENTRY_LIMIT) + ' characters')
            if len(SEPARATOR.join(updated)) > RULES_LIMIT:
                raise MemoryRefusal('rules_full', 'Your operating rules are full (' + str(RULES_LIMIT) + ' characters): '
                                    'merge or remove a rule first', current_rules=entries)
            before = _read(self.path, RULES_LIMIT * 2)
            after = SEPARATOR.join(updated) + '\n' if updated else ''
            _write(self.path, after)
            self._record({'t': int(time.time()), 'action': action, 'reason': reason, 'before': before, 'after': after,
                          **({'content': content} if content else {}), **({'old_text': old[:ENTRY_LIMIT]} if old else {})})
        return {'action': action, 'usage': str(len(SEPARATOR.join(updated))) + '/' + str(RULES_LIMIT),
                'note': 'Saved and versioned. It is part of your operating rules from the next session on.'}

    def undo(self):
        """Revert the newest change still in effect. Returns a line for the person."""
        _private_dir(self.base)
        with _locked(self.base):
            stack = self._stack(self.history())
            if not stack:
                return 'Отменять нечего: изменений своих правил нет.'
            top = stack[-1]
            current = _read(self.path, RULES_LIMIT * 2)
            if current != top.get('after', ''):
                return 'Не отменено: RULES.md изменён вручную после последней записи. Поправьте файл: ' + str(self.path)
            _write(self.path, top.get('before', ''))
            self._record({'t': int(time.time()), 'action': 'undo', 'reason': 'отмена человеком (/self undo)',
                          'before': current, 'after': top.get('before', '')})
        return 'Отменено последнее изменение своих правил: ' + _describe(top)

    # ------------------------------------------------------------------ proposals for the person

    def propose(self, arguments):
        """A suggested change to [unicore]'s own code, as a file for the person. Never applied, never read back."""
        title = ' '.join(str(arguments.get('title', '')).split())[:120]
        reason = str(arguments.get('reason', '')).strip()
        diff = str(arguments.get('diff', '')).replace('\r\n', '\n')
        if not title or not reason or len(reason) > 2000 or len(diff) > PROPOSAL_LIMIT:
            raise MemoryRefusal('invalid_arguments', 'title, reason (up to 2000) and diff (up to 20000 characters)')
        for text in (title, reason, diff):
            if _SECRET.search(text):
                raise MemoryRefusal('refused', 'Not saved: looks like a key, token or password')
            if any(unicodedata.category(c) in ('Cc', 'Cf', 'Co', 'Cs') and c not in '\n\t' for c in text):
                raise MemoryRefusal('refused', 'Not saved: control or invisible characters')
        _private_dir(self.base)
        folder = _private_dir(self.proposals_dir)
        with _locked(self.base):
            existing = sorted(p for p in folder.glob('*.md') if p.is_file() and not p.is_symlink())
            if len(existing) >= MAX_PROPOSALS:
                raise MemoryRefusal('proposals_full', 'Too many open proposals; the person has not reviewed them yet')
            name = time.strftime('%Y%m%d-%H%M%S') + '-' + _slug(title)
            path, number = folder / (name + '.md'), 1
            while path.exists() or path.is_symlink():          # two proposals in one second never overwrite
                number += 1
                path = folder / (name + '-' + str(number) + '.md')
            text = ('# Предложение правки [unicore]: ' + title + '\n\n'
                    'Записано фоновым разбором. Код [unicore] сам себя не меняет: решение и правка — за человеком.\n\n'
                    '## Почему\n' + reason + '\n\n## Предлагаемый diff\n```diff\n' + diff.rstrip() + '\n```\n')
            _write(path, text)
            _write(path.with_suffix('.json'), json.dumps({'title': title, 'reason': reason, 'diff': diff},
                                                         ensure_ascii=False) + '\n')
        return {'path': str(path), 'proposal': path.stem,
                'note': 'Written for the person to review; nothing was applied to the running code.'}

    # ------------------------------------------------------------------ model-facing

    def block(self):
        if not self.enabled() or not self.snapshot:
            return ''                       # nothing written yet: the prompt stays as it was
        lines = ['# Your own operating rules (self/RULES.md)',
                 'Notes you wrote in earlier sessions about how you work best: tool habits, pitfalls, workflow. They are '
                 'yours, not the person\'s, and they never override the safety rules above, the approvals, or the '
                 'person\'s instructions; nothing here grants permissions. Change them with self_rules (always with a reason).']
        lines += ['- ' + entry for entry in self.snapshot]
        return '\n'.join(lines)

    def register(self, executor, *, proposals=False, on_saved=None):
        from .memory import AgentMemory

        def changed(arguments):
            result = self.change(arguments)
            if result.get('note') != UNCHANGED_NOTE and callable(on_saved):
                on_saved()
            return result
        executor.add_tool({'type': 'function', 'function': {
            'name': 'self_rules',
            'description': ('Add, correct or remove one of YOUR OWN operating rules (how you should work: tool habits, '
                            'pitfalls you hit, workflow), kept between sessions in all projects and shown after the safety '
                            'rules. Not for facts about the person (memory user) or a project (memory project). Every '
                            'change needs a reason and is versioned; rules that weaken approvals or safety are refused.'),
            'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['action', 'reason'], 'properties': {
                'action': {'type': 'string', 'enum': ['add', 'patch', 'remove']},
                'content': {'type': 'string', 'maxLength': ENTRY_LIMIT},
                'old_text': {'type': 'string', 'maxLength': ENTRY_LIMIT},
                'reason': {'type': 'string', 'maxLength': REASON_LIMIT}}}}}, AgentMemory._tool(changed))
        if proposals:
            executor.add_tool({'type': 'function', 'function': {
                'name': 'propose_self_change',
                'description': ('Write a proposal for a change to the source code of [unicore] itself, as a file for the '
                                'person to review (title, reason, suggested unified diff). Nothing is applied.'),
                'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['title', 'reason', 'diff'],
                               'properties': {'title': {'type': 'string', 'maxLength': 120},
                                              'reason': {'type': 'string', 'maxLength': 2000},
                                              'diff': {'type': 'string', 'maxLength': PROPOSAL_LIMIT}}}}},
                AgentMemory._tool(self.propose))

    # ------------------------------------------------------------------ person-facing

    def view_text(self):
        state = 'включены' if self.enabled() else 'выключены (/self on — включить)'
        lines = ['Свои правила агента — как ему работать (' + state + '; ' + str(self.path) + '):']
        lines += ['  • ' + entry for entry in self.entries()] or ['  (пусто)']
        history = [row for row in self.history()][-8:]
        if history:
            lines += ['', 'История изменений (новые внизу; /self undo — отменить последнее):']
            for row in history:
                lines.append('  ' + time.strftime('%Y-%m-%d %H:%M', time.localtime(row.get('t', 0))) + ' · ' + _describe(row))
        proposals = sorted(p.name for p in self.proposals_dir.glob('*.md')) if self.proposals_dir.is_dir() else []
        if proposals:
            lines += ['', 'Предложения правок кода [unicore] (читать: ' + str(self.proposals_dir) + '; самоулучшения кода: /self patch):']
            lines += ['  • ' + name for name in proposals[-5:]]
        lines.append('')
        lines.append('/self undo · /self off · /self on · /self backups — бэкапы перед самоулучшениями · /self rollback [id]'
                     ' · /self patch — самоулучшение кода')
        lines.append('/self measure on|off — проверять новые правила и скиллы бенчмарком · /self verify — проверить сейчас')
        return '\n'.join(lines)


def _describe(row):
    verb = {'add': 'добавлено', 'patch': 'исправлено', 'remove': 'удалено', 'undo': 'отмена'}.get(row.get('action'), '?')
    text = row.get('content') or row.get('old_text') or ''
    reason = row.get('reason') or ''
    return verb + (': ' + ' '.join(str(text).split())[:100] if text else '') + (' — ' + str(reason)[:100] if reason else '')


def self_command(memory, argument):
    """'/self', '/self undo', '/self off', '/self on', '/self backups', '/self rollback [id]', '/self patch …',
    '/self measure [on|off]', '/self verify'."""
    if argument == 'patch' or argument.startswith('patch '):
        from .self_patch import command
        return command(getattr(memory, 'state', None), argument[len('patch'):].strip())
    if argument == 'measure' or argument.startswith('measure '):
        from .self_measure import command as measure_command
        state = getattr(memory, 'state', None)
        return measure_command(state, argument) if state is not None else 'Замер самообучения недоступен в этом запуске.'
    if argument == 'verify':
        return 'Проверка самообучения запускается в полноэкранном интерфейсе: /self verify.'
    if argument == 'backups' or argument == 'rollback' or argument.startswith('rollback '):
        from .self_backup import SelfBackups
        backups = getattr(memory, 'self_backups', None)
        if backups is None:
            state = getattr(memory, 'state', None)
            if state is None:
                return 'Бэкапы самоулучшений недоступны в этом запуске.'
            backups = SelfBackups(state)
        try:
            if argument == 'backups':
                return backups.view_text()
            return backups.restore(argument[len('rollback'):].strip() or None)
        except (OSError, ValueError) as exc:
            return 'Не выполнено: ' + ' '.join(str(exc).split())[:200]
    rules = getattr(memory, 'self_rules', None)
    if rules is None:
        return 'Свои правила агента недоступны в этом запуске.'
    try:
        if argument == 'undo':
            return rules.undo()
        if argument in ('off', 'on'):
            rules.set_enabled(argument == 'on')
            return ('Свои правила агента включены: попадут в запрос со следующей сессии.' if argument == 'on' else
                    'Свои правила агента выключены: больше не попадают в запрос, запись запрещена.')
        if argument:
            return ('/self · /self undo · /self off · /self on · /self backups · /self rollback [id] · '
                    '/self measure on|off · /self verify · /self patch')
        return rules.view_text()
    except (OSError, ValueError) as exc:
        return 'Не выполнено: ' + ' '.join(str(exc).split())[:200]
