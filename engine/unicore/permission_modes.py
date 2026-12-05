"""The permission-mode ladder the person controls in the full-screen interface: ОБЫЧНЫЙ, YOLO, YOLO+, ПЛАН.

The owner's ladder (27.11): ОБЫЧНЫЙ asks as usual, YOLO asks only about what matters, YOLO+ never asks.

- ОБЫЧНЫЙ (default): every write, command and web request asks.
- YOLO: edits inside the project, ordinary commands (tests, builds, reading) and web run without asking; it asks
  only about what matters: a secret (keys, .env, .ssh, .git; command_question), a destructive or outward command
  (rm -r, git push / reset --hard / clean, sudo, curl … | sh, kill …; dangerous_command), a write outside the
  project or into a link, and the first run of a hook from a file. Executors' patches and checks go in without asking.
- YOLO+: nothing asks — every write, command, web request, executor patch and hook runs. The person's own «ask»
  rules (/rules) still ask: a rule is the person's explicit wish. The web tools' address checks and a managed
  copy's guard are refusals, not questions, and stay.
- ПЛАН: read-only (plan_mode.py), enforced by the engine for every tool.

The gate sits in front of the launch flags (ToolExecutor.permission_gate): the flags only choose the initial mode,
and switching down really makes tools ask again. Going above what the launch allowed needs one confirmation in the
interface; going down never asks. Only the person switches (slash command, the footer badge, Shift+Tab): there is no
tool for it. A change applies from the next tool call. Nothing is persisted: a resumed session starts in the
launch's initial mode. The exact-file /autonomy grants keep working unchanged as a narrower form.
"""
import os
from pathlib import Path
import re
import stat
import threading

MODES = ('default', 'yolo', 'yolo_plus', 'plan')
CYCLE = ('default', 'yolo', 'yolo_plus', 'plan')
RANK = {'plan': 0, 'default': 1, 'yolo': 2, 'yolo_plus': 3}
LABEL = {'default': 'ОБЫЧНЫЙ', 'yolo': 'YOLO', 'yolo_plus': 'YOLO+', 'plan': 'ПЛАН'}
ICON = {'default': '●', 'yolo': '↯', 'yolo_plus': '⇈', 'plan': '✎'}
STYLE = {'default': 'class:mode.default', 'yolo': 'class:mode.yolo', 'yolo_plus': 'class:mode.plus', 'plan': 'class:mode.plan'}
SHORT = {'default': 'каждая правка и команда спрашивает разрешения',
         'yolo': 'спрашивает только о важном: секреты, удаление, push, команды вне проекта',
         'yolo_plus': 'ничего не спрашивает',
         'plan': 'только чтение и поиск, затем план; ничего не меняется'}
EXPLAIN = {'default': 'ОБЫЧНЫЙ: каждая правка и команда спрашивает разрешения',
           'yolo': 'YOLO: правки, обычные команды и веб без вопросов; спрашивает только о важном — ключи, .git, удаление, push, sudo, запись вне проекта (откат правок — /undo)',
           'yolo_plus': 'YOLO+: ничего не спрашивает — правки, любые команды, веб, патчи исполнителей и хуки (спросят только ваши правила /rules)',
           'plan': 'ПЛАН: агент только читает и ищет, затем предлагает план · /plan — выйти'}

# The panel under the mode menu (described_list.py): what the mode does and what still asks.
DESCRIBE = {
    'default': 'Каждая запись файла, команда и запрос в интернет спрашивают вас. Самый осторожный режим: '
               'подходит для чужого или важного проекта.',
    'yolo': 'Правки файлов, обычные команды (тесты, сборка, чтение) и интернет — без вопросов, откат правок — '
            '/undo. Спрашивает только о важном: ключи и пароли, .git, удаление файлов, git push и reset --hard, '
            'sudo, запись вне проекта и первый запуск хуков из файла.',
    'yolo_plus': 'Ничего не спрашивает: правки, любые команды, интернет, патчи исполнителей и хуки идут сами. '
                 'Спросят только ваши собственные правила из /rules. Для своего проекта, когда вы рядом.',
    'plan': 'Только чтение и поиск: агент изучает проект и предлагает план по шагам. Ничего не меняется, '
            'пока вы не выйдете из плана (/plan).',
}

# Names that run code or hold configuration when the project is built, installed or tested: always ask.
_EXEC_NAMES = frozenset(('makefile', 'gnumakefile', 'package.json', 'pyproject.toml', 'setup.cfg', 'tox.ini',
                         'noxfile.py', 'dockerfile', 'containerfile', 'justfile', 'gemfile', 'rakefile',
                         'build.gradle', 'cargo.toml', 'build.rs', 'go.mod', 'pom.xml', 'compose.yaml',
                         'docker-compose.yml', 'docker-compose.yaml'))
_EXEC_SUFFIXES = frozenset(('.sh', '.bash', '.zsh', '.fish', '.ps1', '.bat', '.cmd', '.command', '.pem', '.key',
                            '.p12', '.pfx'))
_WRITE_TOOLS = ('write_file', 'edit_file', 'multi_edit')
_COMMAND_TOOLS = ('run_command', 'start_command')


def initial_mode(allow_write=False, allow_command=False):
    """The launch flags only choose where the ladder starts (and what needs no confirmation)."""
    if allow_write and allow_command:
        return 'yolo_plus'
    if allow_write:
        return 'yolo'
    return 'default'      # --allow-command alone has no ladder rung of its own: it starts asking (safer)


def _safe_arguments(args):
    from .attempts import require_safe_approval, RecoveryRequired
    try:
        require_safe_approval(args)
        return True
    except (RecoveryRequired, ValueError, TypeError):
        return False


_SENSITIVE = re.compile(r'(?i)(?:secret|credential|password|token|private[_-]?key|id_rsa|id_ed25519|'
                        r'(?:^|[/\\])\.(?:env(?:[./_-]|$)|ssh(?:/|$)|aws(?:/|$)|gnupg(?:/|$)|netrc$|npmrc$))')
_WORD = re.compile(r'''[^\s"'`;|&<>()=,\[\]{}]+''')
_EXTENSION = re.compile(r'\.[A-Za-z0-9]{1,5}$')


def _sensitive_word(value):
    """The part of one command argument that names a secret file or variable, or ''.

    A plain argument (a path, a flag) is checked whole, as the journal does. A script passed as one argument
    (sh -c '…', python -c '…', a heredoc) is checked word by word, and only words that are a path, a file name or a
    variable count: «select tokens from message» is ordinary text, «cat ~/.ssh/id_rsa», «secrets.txt» and
    «$API_TOKEN» are not."""
    if not any(char.isspace() for char in value):
        found = _SENSITIVE.search(value)
        return found.group(0) if found else ''
    for word in _WORD.findall(value):
        named = (any(char in word for char in '/\\$~') or word.startswith('.') or _EXTENSION.search(word)
                 or (os.name == 'nt' and word.count('%') >= 2))
        if named and _SENSITIVE.search(word):
            return word[:40]
    return ''


def command_question(args):
    """Why YOLO+ still asks about this command: a short reason for the card, or '' when it may simply run."""
    import json
    import unicodedata
    from .context_import import _SECRET_PATTERNS
    if not isinstance(args, dict):
        return 'непонятные аргументы команды'
    try:
        text = json.dumps(args, ensure_ascii=False, allow_nan=False)
        if len(json.dumps(args, ensure_ascii=True, allow_nan=False)) > 16384:
            return 'команда слишком длинная, чтобы показать её целиком'
    except (TypeError, ValueError):
        return 'непонятные аргументы команды'
    values = []

    def visit(value):
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                visit(key); visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(args)
    if any(re.search(pattern, text) for pattern in _SECRET_PATTERNS):
        return 'в команде есть значение, похожее на ключ или пароль'
    if any(unicodedata.category(char) in ('Cc', 'Cf') and char not in '\n\t' for value in values for char in value):
        return 'в команде есть скрытые управляющие символы'
    for key in ('path', 'cwd'):
        if isinstance(args.get(key), str) and _SENSITIVE.search(args[key]):
            return 'папка или файл похожи на секретные: «' + args[key][:40] + '»'
    for value in args.get('argv', []) if isinstance(args.get('argv'), list) else []:
        word = _sensitive_word(value) if isinstance(value, str) else ''
        if word:
            return 'упомянут секретный файл или переменная: «' + word + '»'
    return ''


# What YOLO still asks about among commands: they delete, push outward, change the system or run what a download
# says. Matched on the whole command line, words only (rm in «npm run format» does not count).
_DANGER = [(re.compile(pattern, re.I), reason) for pattern, reason in (
    (r'(^|[\s;&|(])rm\s+(-\S*[rRf]|--recursive|--force)', 'удаляет файлы (rm -r/-f)'),
    (r'(^|[\s;&|(])(rmdir|shred|unlink)\s', 'удаляет файлы'),
    (r'(^|[\s;&|(])find\s.*\s-delete\b', 'удаляет файлы (find -delete)'),
    (r'\bgit\s+push\b', 'отправляет изменения наружу (git push)'),
    (r'\bgit\s+reset\s+.*--hard\b|\bgit\s+reset\s+--hard\b', 'стирает незакоммиченное (git reset --hard)'),
    (r'\bgit\s+clean\b', 'удаляет неотслеживаемые файлы (git clean)'),
    (r'\bgit\s+(checkout|restore)\s+(--\s|\.(\s|$))', 'отбрасывает изменения (git checkout/restore)'),
    (r'\bgit\s+branch\s+-D\b|\bgit\s+push\s.*--delete\b', 'удаляет ветку'),
    (r'(^|[\s;&|(])(sudo|su|doas)\s', 'с правами администратора'),
    (r'(^|[\s;&|(])(dd|mkfs\S*|fdisk|parted|diskpart|format)\s', 'работает с дисками'),
    (r'(^|[\s;&|(])(shutdown|reboot|halt|poweroff)\b', 'выключает или перезагружает компьютер'),
    (r'(^|[\s;&|(])(kill|pkill|killall|taskkill)\s', 'завершает процессы'),
    (r'(^|[\s;&|(])(chmod|chown)\s+(-\S*R|--recursive)', 'меняет права у всей папки'),
    (r'(curl|wget|iwr|invoke-webrequest)\b.*\|\s*(sh|bash|zsh|python\d*|iex|invoke-expression)\b',
     'запускает скачанный скрипт'),
    (r'\b(npm|pnpm|yarn|cargo|twine|gem)\s+publish\b', 'публикует пакет'),
    (r'\bdocker\s+(rm|rmi|system\s+prune|volume\s+rm)\b', 'удаляет контейнеры или образы'),
    (r'\b(apt|apt-get|dnf|yum|pacman|brew|winget|choco)\s+(remove|purge|uninstall|-R)\b|\bpip\d*\s+uninstall\b',
     'удаляет программы'),
    (r'\bremove-item\b.*-recurse|(^|[\s;&|(])(del|erase)\s+/[sq]|(^|[\s;&|(])(rd|rmdir)\s+/s', 'удаляет файлы'),
    (r'(^|[\s;&|(])(crontab|systemctl|launchctl|schtasks|reg)\s', 'меняет настройки системы'),
)]


def dangerous_command(args):
    """Why YOLO asks about this command (it deletes, pushes, changes the system …), or ''."""
    argv = args.get('argv') if isinstance(args, dict) else None
    if not isinstance(argv, list):
        return ''
    line = ' '.join(str(item) for item in argv)
    for pattern, reason in _DANGER:
        if pattern.search(line):
            return reason
    return ''


def question_in_yolo(args):
    """The one reason YOLO gives on the card for a command, or '' when it runs without asking."""
    return command_question(args) or dangerous_command(args)


class _Asking(threading.local):
    by_rule = False


ASKING = _Asking()       # set while the person's own «ask» rule asks (tools.py): even YOLO+ asks then


def write_is_routine(core, name, args):
    """True when YOLO may run this write without asking. Anything unusual answers False: then the person is asked."""
    if name not in _WRITE_TOOLS or not isinstance(args, dict) or not isinstance(args.get('path'), str):
        return False
    if name == 'write_file' and args.get('overwrite') is True:
        return False
    if name == 'edit_file' and args.get('replace_all') is True:
        return False
    if name == 'multi_edit' and any(not isinstance(item, dict) or item.get('replace_all') is True
                                    for item in args.get('edits', ())):
        return False
    if not _safe_arguments(args) or getattr(core, '_managed_layout', None) is not None:
        return False
    from .autonomy import _RESERVED
    from .working_snapshot import safe_path
    root = Path(core.root)
    relative = Path(args['path'])
    try:
        if relative.is_absolute():
            relative = relative.relative_to(root)
        safe_path(relative.as_posix())
    except (ValueError, RuntimeError, OSError):
        return False
    parts = relative.parts
    lowered = [part.lower() for part in parts]
    if (any(part.startswith('.') or part in _RESERVED for part in lowered)
            or Path(lowered[-1]).stem in _RESERVED or lowered[-1] in _EXEC_NAMES
            or Path(lowered[-1]).suffix in _EXEC_SUFFIXES):
        return False
    runtime = Path(__file__).resolve().parent
    current = root
    try:
        for part in parts:
            current = current / part
            if os.path.islink(current):
                return False
        target = root / relative
        if target == runtime or runtime in target.resolve().parents:
            return False
        if os.path.lexists(target):
            info = os.lstat(target)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
    except OSError:
        return False
    return True


# What even YOLO asks about: keys and credentials, git internals, environment secrets (the owner: everything else
# inside the project runs without a question in YOLO and YOLO+; /undo restores any of these writes).
_SECRET_PARTS = frozenset(('.git', '.ssh', '.gnupg', '.aws', 'credentials', 'secrets', '.netrc', '.npmrc', '.pypirc'))
_SECRET_SUFFIXES = frozenset(('.pem', '.key', '.p12', '.pfx', '.jks', '.keystore'))


def write_is_yolo(core, name, args):
    """YOLO/YOLO+: any write inside the project, overwrite and replace_all included, except secrets, .git, links,
    hard links, [unicore]'s own files and a managed copy. False means: ask the person."""
    if name not in _WRITE_TOOLS or not isinstance(args, dict) or not isinstance(args.get('path'), str):
        return False
    if not _safe_arguments(args) or getattr(core, '_managed_layout', None) is not None:
        return False
    from .working_snapshot import safe_path
    root = Path(core.root)
    relative = Path(args['path'])
    try:
        if relative.is_absolute():
            relative = relative.relative_to(root)
        safe_path(relative.as_posix())
    except (ValueError, RuntimeError, OSError):
        return False
    lowered = [part.lower() for part in relative.parts]
    if (any(part in _SECRET_PARTS for part in lowered) or Path(lowered[-1]).suffix in _SECRET_SUFFIXES
            or lowered[-1] == '.env' or lowered[-1].startswith('.env.') or lowered[-1].startswith('id_')):
        return False
    runtime = Path(__file__).resolve().parent
    current = root
    try:
        for part in relative.parts:
            current = current / part
            if os.path.islink(current):
                return False
        target = root / relative
        if target == runtime or runtime in target.resolve().parents:
            return False
        if os.path.lexists(target):
            info = os.lstat(target)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
    except OSError:
        return False
    return True


class PermissionLadder:
    def __init__(self, *, initial='default', agent=None, on_change=()):
        if initial not in MODES or initial == 'plan':
            raise ValueError('Invalid initial permission mode')
        self.initial = initial
        self.mode = initial
        self.before_plan = initial
        self.agent = agent
        self.on_change = list(on_change)
        self._lock = threading.Lock()
        # «A — разрешать до конца сессии» in the approval card: project file edits (the same files YOLO covers)
        # and exact command lines the person allowed once. Only for this run; never written anywhere.
        self.session_writes = False
        self.session_commands = set()

    def allow_for_session(self, name, arguments):
        """Remember an «always» answer; returns a short phrase for the notice, or None when not offered."""
        if name in _WRITE_TOOLS:
            self.session_writes = True
            return 'правки файлов проекта (кроме секретов, .git и исполняемых) — без вопросов до конца сессии'
        if name in _COMMAND_TOOLS and isinstance(arguments, dict) and isinstance(arguments.get('argv'), list):
            self.session_commands.add(tuple(map(str, arguments['argv'])))
            return 'команда «' + ' '.join(map(str, arguments['argv']))[:80] + '» — без вопросов до конца сессии'
        return None

    # --- the gate in front of the allow flags (ToolExecutor.execute) ----------------------------------------
    def auto_approves(self, core, name, kind, arguments):
        mode = self.mode
        if mode == 'plan':
            return False
        if kind == 'write' and self.session_writes and write_is_yolo(core, name, arguments):
            return True
        if (kind == 'command' and name in _COMMAND_TOOLS and isinstance(arguments, dict)
                and isinstance(arguments.get('argv'), list) and tuple(map(str, arguments['argv'])) in self.session_commands
                and _safe_arguments(arguments)):
            return True
        if mode == 'default':
            return False
        if mode == 'yolo_plus':
            # The owner (27.11): YOLO+ never asks. A managed copy keeps its guard (a refusal, not a question).
            return not (kind == 'write' and getattr(core, '_managed_layout', None) is not None)
        if kind == 'write':
            return write_is_yolo(core, name, arguments)
        if kind == 'command':
            return name in _COMMAND_TOOLS and question_in_yolo(arguments) == ''
        if kind == 'web':
            return _safe_arguments(arguments)
        return False

    def approves_request(self, name):
        """The other questions (an executor's patch or check, a hook's first run, an outside agent's permission):
        True when the current mode answers them itself. The person's own «ask» rule is never answered here."""
        if ASKING.by_rule:
            return False
        if self.mode == 'yolo_plus':
            return True
        return self.mode == 'yolo' and name in ('verify_child', 'integrate_child', 'verify_goal')

    # --- switching (the person only) ------------------------------------------------------------------------
    def needs_confirmation(self, target):
        return RANK[target] > RANK[self.initial] and target != self.mode

    def select(self, target):
        """Switch; returns the notice. The caller asked for confirmation first when needs_confirmation(target)."""
        if target not in MODES:
            raise ValueError('Неизвестный режим.')
        with self._lock:
            previous = self.mode
            if target == 'plan' and previous != 'plan':
                self.before_plan = previous
            if self.agent is not None and callable(getattr(self.agent, 'set_plan_mode', None)):
                self.agent.set_plan_mode(target == 'plan')
            self.mode = target
        for callback in self.on_change:
            callback(target)
        if target == previous:
            return 'Режим уже ' + LABEL[target] + ': ' + SHORT[target] + '.'
        return 'Режим ' + LABEL[target] + ': ' + SHORT[target] + '. Действует со следующего шага агента.'

    def toggle_plan(self):
        """(/plan) Into plan mode, or back to exactly the mode it left."""
        return self.select(self.before_plan if self.mode == 'plan' else 'plan')

    def next_mode(self):
        return CYCLE[(CYCLE.index(self.mode) + 1) % len(CYCLE)]

    def instruction(self):
        """Extra system text for the request, or None."""
        if self.mode == 'yolo_plus':
            from .autonomy import PLUS_INSTRUCTION
            return PLUS_INSTRUCTION
        return None

    def explanation(self, allow_web=False):
        text = EXPLAIN[self.mode]
        if allow_web and self.mode != 'plan':
            text = text.replace('веб — с вопросом', 'веб разрешён флагом запуска')
        return text


def rule_may_allow(core, name, kind, arguments):
    """An «allow» rule (permission_rules.py) lets the action run without asking only past the hard checks: the
    YOLO write checks for edits, no secret-looking arguments for commands and the web. Never in ПЛАН."""
    if getattr(getattr(core, 'permission_gate', None), 'mode', None) == 'plan':
        return False
    if kind == 'write':
        return write_is_yolo(core, name, arguments)
    if kind in ('command', 'web'):
        return _safe_arguments(arguments)
    return False
