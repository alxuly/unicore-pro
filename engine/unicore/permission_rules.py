"""Permission rules by pattern: what runs without asking, what always asks, what is refused.

Files: `<state dir>/permissions.json` (yours) and `<project>/.unicore/permissions.json` (the project's), both
    {"allow": ["command: pytest *"], "ask": ["command: git push *"], "deny": ["command: rm -rf *", "path: .env*"]}

A rule is «kind: pattern». Kinds:
  command  the command line (argv joined by spaces); `*` matches anything, «pytest *» also matches plain «pytest»
  write    a file the agent writes or edits (path inside the project, `*` within a folder, `**` across folders,
           a pattern without «/» matches any file or folder name: «.env*», «secrets»)
  read     a file a read tool opens (the same patterns)
  path     read and write together
  web      a web address or search query; a bare host («github.com») matches that site and its subdomains
  tool     a tool by name, whatever its arguments («tool: start_command»)

Order: deny wins, then ask, then allow; then the permission mode (ОБЫЧНЫЙ / YOLO / YOLO+) decides as before.
- deny refuses in every mode, also YOLO+, auto-edit grants and «до конца сессии» answers.
- ask makes the action ask even in YOLO/YOLO+.
- allow lets an action run without asking, but never past the hard checks: secret-looking arguments, keys, .git,
  links and files outside the project still ask (the checks of YOLO). Only your own file may allow: a project
  (for instance a cloned repository) cannot grant itself permissions, so its «allow» lines are ignored.
deny and ask also look inside shell wrappers («bash -lc "a && rm -rf x"» is checked part by part) and ignore case;
allow only matches the whole plain command, case-sensitively.
"""
import json
import os
from pathlib import Path, PurePosixPath
import re
import threading

ACTIONS = ('deny', 'ask', 'allow')
WORD = {'deny': 'запрещено', 'ask': 'спрашивать', 'allow': 'можно'}
KINDS = ('command', 'write', 'read', 'path', 'web', 'tool')
_ALIASES = {'cmd': 'command', 'run': 'command', 'bash': 'command', 'shell': 'command', 'edit': 'write',
            'file': 'path', 'url': 'web', 'fetch': 'web', 'search': 'web'}
_WRITE_TOOLS = ('write_file', 'edit_file', 'multi_edit')
_SHELLS = frozenset(('sh', 'bash', 'zsh', 'dash', 'fish', 'ksh', 'cmd', 'cmd.exe', 'powershell', 'powershell.exe',
                     'pwsh', 'pwsh.exe', 'bash.exe'))
_SHELL_FLAGS = frozenset(('-c', '-lc', '-ic', '-cl', '/c', '/C', '/k', '/K', '-command', '-Command', '-c:'))
_PREFIXES = frozenset(('sudo', 'doas', 'env', 'nohup', 'time', 'command', 'exec', 'nice', 'xargs'))
_SPLIT = re.compile(r'\s*(?:&&|\|\||;|\||\n|`|\$\()\s*')


def parse(text):
    """'command: pytest *' -> ('command', 'pytest *'); ValueError with a plain message otherwise."""
    if not isinstance(text, str) or ':' not in text:
        raise ValueError('Правило пишется так: «вид: шаблон», например «command: pytest *» или «path: .env*».')
    kind, pattern = text.split(':', 1)
    kind = _ALIASES.get(kind.strip().lower(), kind.strip().lower())
    pattern = ' '.join(pattern.split()) if kind in ('command', 'web', 'tool') else pattern.strip()
    if kind not in KINDS:
        raise ValueError('Неизвестный вид «' + kind + '». Виды: ' + ', '.join(KINDS) + '.')
    if not pattern:
        raise ValueError('Пустой шаблон в правиле «' + text.strip() + '».')
    if len(pattern) > 500:
        raise ValueError('Слишком длинный шаблон.')
    return kind, pattern


def _glob(pattern, *, path):
    """Glob -> regex body. In paths `*` stays inside a folder and `**` crosses folders; elsewhere `*` is anything.
    [*] [?] [[] are literal characters (how a rule names a real asterisk)."""
    out, i = [], 0
    while i < len(pattern):
        if pattern[i] == '[' and i + 2 < len(pattern) and pattern[i + 2] == ']' and pattern[i + 1] in '*?[':
            out.append(re.escape(pattern[i + 1]))
            i += 3
            continue
        if path and pattern.startswith('**/', i):
            out.append('(?:.*/)?')
            i += 3
            continue
        if pattern.startswith('**', i):
            out.append('.*')
            i += 2
            continue
        char = pattern[i]
        if char == '*':
            out.append('[^/]*' if path else '.*')
        elif char == '?':
            out.append('[^/]' if path else '.')
        else:
            out.append(re.escape(char))
        i += 1
    return ''.join(out)


def _match(kind, pattern, text, *, fold):
    flags = re.IGNORECASE | re.DOTALL if fold else re.DOTALL
    if kind == 'command':
        body = pattern[:-2] if pattern.endswith(' *') else pattern
        regex = _glob(body, path=False) + ('(?: .*)?' if pattern.endswith(' *') else '')
        return re.fullmatch(regex, text, flags) is not None
    if kind == 'tool':
        return re.fullmatch(_glob(pattern, path=False), text, flags) is not None
    if kind == 'web':
        if '*' not in pattern and '://' not in pattern and '/' not in pattern and '.' in pattern:
            host = _host(text)
            return host is not None and (host.lower() == pattern.lower() or host.lower().endswith('.' + pattern.lower()))
        return re.fullmatch(_glob(pattern, path=False), text, flags) is not None
    # paths
    pattern = pattern.replace('\\', '/')
    if pattern.endswith('/'):
        pattern += '**'
    if pattern.startswith('./'):
        pattern = pattern[2:]
    if '/' not in pattern.rstrip('/'):
        part = _glob(pattern, path=True)
        return any(re.fullmatch(part, piece, flags) for piece in text.split('/') if piece)
    if pattern.startswith('/') and not text.startswith('/'):
        pattern = pattern[1:]
    return re.fullmatch(_glob(pattern, path=True), text, flags) is not None


def _host(url):
    match = re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*://(?:[^@/]*@)?(\[[^\]]*\]|[^:/?#]*)', url or '')
    return match.group(1) if match else None


def _relative(root, value):
    text = str(value).replace('\\', '/')
    if root is not None:
        try:
            candidate = Path(value)
            if candidate.is_absolute():
                return PurePosixPath(candidate.resolve().relative_to(Path(root).resolve()).as_posix()).as_posix()
        except (ValueError, OSError, RuntimeError):
            return text
    while text.startswith('./'):
        text = text[2:]
    return text


def _command_texts(argv):
    """(plain text, variants for deny/ask): the whole line, the program by its base name, shell-wrapped parts."""
    words = [str(word) for word in argv]
    plain = ' '.join(' '.join(words).split())
    variants = {plain}
    pending = [words]
    while pending:
        current = pending.pop()
        while current and (current[0] in _PREFIXES or re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', current[0])):
            current = current[1:]
        if not current:
            continue
        base = re.split(r'[\\/]', current[0])[-1]
        named = [base] + current[1:]
        variants.add(' '.join(' '.join(current).split()))
        variants.add(' '.join(' '.join(named).split()))
        if base.lower() in _SHELLS:
            for index, word in enumerate(current[1:-1], start=1):
                if word in _SHELL_FLAGS or word.lower() in _SHELL_FLAGS:
                    inner = ' '.join(current[index + 1:])
                    for piece in _SPLIT.split(inner):
                        if piece.strip():
                            pending.append(piece.strip().strip('"\'').split())
                    break
    variants.discard('')
    return plain, variants


def targets(name, kind, arguments, root=None):
    """[(kind, plain text, variants)] this call is checked against."""
    found = [('tool', name, {name})]
    if not isinstance(arguments, dict):
        return found
    if isinstance(arguments.get('argv'), list) and (kind == 'command' or name in ('run_command', 'start_command')):
        plain, variants = _command_texts(arguments['argv'])
        found.append(('command', plain, variants))
    elif kind == 'command' and isinstance(arguments.get('command'), str):
        plain, variants = _command_texts(arguments['command'].split())
        found.append(('command', plain, variants))
    paths = []
    if isinstance(arguments.get('path'), str):
        paths.append(arguments['path'])
    for key in ('paths', 'files'):
        if isinstance(arguments.get(key), list):
            paths += [item for item in arguments[key] if isinstance(item, str)]
    writing = kind == 'write' or name in _WRITE_TOOLS
    for value in paths:
        text = _relative(root, value)
        found.append(('write' if writing else 'read', text, {text}))
    if kind == 'web' or name in ('web_fetch', 'web_search'):
        for key in ('url', 'query'):
            if isinstance(arguments.get(key), str):
                found.append(('web', arguments[key], {arguments[key]}))
    return found


class Verdict:
    __slots__ = ('action', 'rule', 'source')

    def __init__(self, action, rule, source):
        self.action, self.rule, self.source = action, rule, source

    def __repr__(self):
        return 'Verdict(%r, %r, %r)' % (self.action, self.rule, self.source)

    def refusal(self):
        where = 'ваше' if self.source == 'personal' else 'проекта'
        return ('Запрещено правилом (' + where + '): «' + self.rule + '». Не повторяйте это действие и не обходите '
                'правило другим способом; если оно нужно, спросите человека (он может изменить правила: /rules).')


class PermissionRules:
    def __init__(self, state_dir, project):
        self.personal = Path(state_dir) / 'permissions.json'
        self.project_root = Path(project) if project is not None else None
        self.project = self.project_root / '.unicore' / 'permissions.json' if self.project_root is not None else None
        self._cache = {}
        self._lock = threading.RLock()
        self.errors = {}

    # --- reading -----------------------------------------------------------------------------------------
    def _load(self, path):
        if path is None:
            return {}
        try:
            info = os.stat(path)
        except OSError:
            self.errors.pop(str(path), None)
            return {}
        key = (info.st_mtime_ns, info.st_size)
        with self._lock:
            cached = self._cache.get(str(path))
            if cached is not None and cached[0] == key:
                return cached[1]
            rules, problems = {}, []
            try:
                data = json.loads(Path(path).read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    raise ValueError('ожидался объект {"allow": [...], "ask": [...], "deny": [...]}')
                for action in ACTIONS:
                    lines = data.get(action, [])
                    if not isinstance(lines, list):
                        raise ValueError('«' + action + '» должен быть списком строк')
                    parsed = []
                    for line in lines:
                        try:
                            parsed.append((line, *parse(line)))
                        except ValueError as exc:
                            problems.append(str(exc))
                    rules[action] = parsed
                if problems:
                    self.errors[str(path)] = 'пропущены неверные правила: ' + problems[0]
                else:
                    self.errors.pop(str(path), None)
            except (OSError, UnicodeError, ValueError) as exc:
                self.errors[str(path)] = 'файл не читается: ' + str(exc)[:160]
                rules = {}
            self._cache[str(path)] = (key, rules)
            return rules

    def sources(self):
        return (('personal', self.personal, self._load(self.personal)),
                ('project', self.project, self._load(self.project)))

    def numbered(self):
        """[(number, source, action, line, honoured)] in the order /rules shows them."""
        rows, number = [], 0
        for source, _path, rules in self.sources():
            for action in ACTIONS:
                for line, _kind, _pattern in rules.get(action, ()):
                    number += 1
                    rows.append((number, source, action, line, not (source == 'project' and action == 'allow')))
        return rows

    # --- deciding ----------------------------------------------------------------------------------------
    def decide(self, name, kind, arguments, root=None):
        """Verdict('deny'|'ask'|'allow', rule, source) or None when no rule speaks about this call."""
        root = root if root is not None else self.project_root
        found = targets(name, kind, arguments, root)
        loaded = self.sources()
        for action in ('deny', 'ask'):
            for source, _path, rules in loaded:
                for line, rule_kind, pattern in rules.get(action, ()):
                    for target_kind, _plain, variants in found:
                        if rule_kind == target_kind or (rule_kind == 'path' and target_kind in ('read', 'write')):
                            if any(_match(rule_kind, pattern, text, fold=True) for text in variants):
                                return Verdict(action, line, source)
        rules = loaded[0][2]
        relevant = [item for item in found if item[0] != 'tool'] or found
        for line, rule_kind, pattern in rules.get('allow', ()):
            # An allow rule must cover every target of the call (all paths of a multi-file call).
            hits = [item for item in relevant
                    if (rule_kind == item[0] or (rule_kind == 'path' and item[0] in ('read', 'write')))
                    and _match(rule_kind, pattern, item[1], fold=False)]
            if hits and len(hits) == len(relevant):
                return Verdict('allow', line, 'personal')
            if rule_kind == 'tool' and _match('tool', pattern, name, fold=False):
                return Verdict('allow', line, 'personal')
        return None

    # --- changing (the person only: /rules and the approval card) ------------------------------------------
    def add(self, action, line, *, project=False):
        if action not in ACTIONS:
            raise ValueError('Действие: allow, ask или deny.')
        if project and action == 'allow':
            raise ValueError('В правила проекта можно записать только ask или deny: проект не может разрешать сам себе.')
        kind, pattern = parse(line)
        text = kind + ': ' + pattern
        path = self.project if project else self.personal
        if path is None:
            raise ValueError('Нет папки проекта.')
        with self._lock:
            data = self._raw(path)
            lines = data.setdefault(action, [])
            if text not in lines:
                lines.append(text)
            self._save(path, data, private=not project)
        return text

    def remove(self, number):
        for row_number, source, action, line, _honoured in self.numbered():
            if row_number == number:
                path = self.personal if source == 'personal' else self.project
                with self._lock:
                    data = self._raw(path)
                    if line in data.get(action, []):
                        data[action].remove(line)
                        self._save(path, data, private=source == 'personal')
                return source, action, line
        raise ValueError('Нет правила с номером %s.' % number)

    def _raw(self, path):
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError, ValueError) as exc:
            raise ValueError('Файл правил повреждён (' + str(path) + '): ' + str(exc)[:120] +
                             '. Исправьте его вручную или удалите.') from None
        if not isinstance(data, dict):
            raise ValueError('Файл правил повреждён: ' + str(path))
        return data

    def _save(self, path, data, *, private):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        ordered = {action: data[action] for action in ACTIONS if data.get(action)}
        ordered.update({key: value for key, value in data.items() if key not in ACTIONS})
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if private:
            try:
                os.chmod(temporary, 0o600)
            except OSError:
                pass
        os.replace(temporary, path)
        self._cache.pop(str(path), None)

    # --- /rules -----------------------------------------------------------------------------------------
    def command(self, arguments):
        words = (arguments or '').strip()
        if not words:
            return self.describe()
        head, _, rest = words.partition(' ')
        project = False
        if head.lower() in ('project', 'проект'):
            project = True
            head, _, rest = rest.strip().partition(' ')
        head = head.lower()
        try:
            if head in ('remove', 'rm', 'delete', 'убрать', 'удалить'):
                source, action, line = self.remove(int(rest.strip()))
                return 'Убрано правило (' + ('ваше' if source == 'personal' else 'проекта') + '): ' + WORD[action] + ' · ' + line
            if head in ACTIONS:
                text = self.add(head, rest, project=project)
                return ('Добавлено в ' + ('правила проекта' if project else 'ваши правила') + ': ' + WORD[head] + ' · ' + text +
                        '. Действует со следующего шага агента.')
        except ValueError as exc:
            return str(exc)
        return ('Не понял. Примеры: /rules allow command: pytest *  ·  /rules deny path: .env*  ·  '
                '/rules project ask command: git push *  ·  /rules remove 2')

    def describe(self):
        lines = ['Правила разрешений — сначала «запрещено», потом «спрашивать», потом «можно», потом режим.']
        rows = self.numbered()
        for source, path, _rules in self.sources():
            title = 'Ваши' if source == 'personal' else 'Проекта'
            lines.append('')
            lines.append(title + ' · ' + ('.unicore/permissions.json' if source == 'project' else str(path)))
            mine = [row for row in rows if row[1] == source]
            if str(path) in self.errors:
                lines.append('  ! ' + self.errors[str(path)])
            if not mine:
                lines.append('  (нет)')
            for number, _source, action, line, honoured in mine:
                lines.append('  %2d  %-11s %s%s' % (number, WORD[action], line,
                                                    '' if honoured else '   ← не действует: проект не может разрешать сам себе'))
        lines += ['',
                  'Добавить: /rules allow command: npm test *  ·  /rules deny path: .env*  ·  /rules ask web: *',
                  'В правила проекта (только ask/deny): /rules project deny command: rm -rf *  ·  убрать: /rules remove N',
                  'Виды: command (команда), write (запись), read (чтение), path (чтение и запись), web, tool (инструмент).',
                  '«можно» не отменяет главных проверок: ключи, .git и файлы вне проекта всё равно спросят.']
        return '\n'.join(lines)


# --- «Всегда так» in the approval card ---------------------------------------------------------------------
_NEVER_WIDEN = frozenset(('rm', 'rmdir', 'del', 'erase', 'rd', 'sudo', 'su', 'doas', 'dd', 'mkfs', 'chmod', 'chown',
                          'curl', 'wget', 'ssh', 'scp', 'rsync', 'mv', 'kill', 'pkill', 'killall', 'shutdown',
                          'reboot', 'format', 'diskutil', 'security', 'launchctl', 'reg', 'netsh', 'sc'))
_RISKY = frozenset((('git', 'push'), ('git', 'reset'), ('git', 'clean'), ('git', 'rebase'), ('git', 'checkout'),
                    ('git', 'filter-branch'), ('git', 'rm'), ('npm', 'publish'), ('cargo', 'publish'),
                    ('docker', 'rm'), ('docker', 'rmi'), ('docker', 'system'), ('kubectl', 'delete'),
                    ('kubectl', 'apply'), ('terraform', 'apply'), ('terraform', 'destroy'), ('pip', 'uninstall'),
                    ('brew', 'uninstall'), ('gh', 'release'), ('gh', 'repo')))
_INTERPRETERS = frozenset(('python', 'python3', 'py', 'node', 'ruby', 'perl', 'php', 'deno', 'bun', 'osascript',
                           'java'))
_RUNNERS = frozenset((('uv', 'run'), ('poetry', 'run'), ('pipenv', 'run'), ('bundle', 'exec'), ('npm', 'exec'),
                      ('pnpm', 'exec'), ('pnpm', 'dlx'), ('yarn', 'dlx'), ('npm', 'run'), ('pnpm', 'run'),
                      ('yarn', 'run'), ('go', 'run'), ('cargo', 'run')))
_PLAIN_WORD = re.compile(r'^[A-Za-z][A-Za-z0-9_.:+-]*$')


def _literal(text):
    return re.sub(r'([*?\[])', r'[\1]', text)


def suggest(argv):
    """The rule «Всегда так» saves for a command: its program and subcommand with « *», or the exact line when
    widening it would also allow something dangerous."""
    words = [str(word) for word in argv if str(word) != '']
    if not words:
        return None
    exact = 'command: ' + _literal(' '.join(' '.join(words).split()))
    first = re.split(r'[\\/]', words[0])[-1]
    lower = first.lower()
    if lower.endswith('.exe'):
        lower = lower[:-4]
    if lower in _SHELLS or lower in _NEVER_WIDEN or not _PLAIN_WORD.match(first):
        return exact
    if lower in _INTERPRETERS:
        if len(words) >= 3 and words[1] == '-m' and _PLAIN_WORD.match(words[2]):
            return 'command: ' + first + ' -m ' + words[2] + ' *'
        return exact
    second = words[1] if len(words) > 1 else None
    if second is not None and (lower, second.lower()) in _RISKY:
        return exact
    if second is not None and (lower, second.lower()) in _RUNNERS:
        if len(words) > 2 and _PLAIN_WORD.match(words[2]):
            if words[2].lower() in _NEVER_WIDEN or words[2].lower() in _INTERPRETERS or words[2].lower() in _SHELLS:
                return exact
            return 'command: ' + first + ' ' + second + ' ' + words[2] + ' *'
        return exact
    if second is not None and _PLAIN_WORD.match(second) and not second.startswith('-') and '.' not in second:
        return 'command: ' + first + ' ' + second + ' *'
    return 'command: ' + first + ' *'


def for_project(state_dir, project):
    return PermissionRules(state_dir, project)
