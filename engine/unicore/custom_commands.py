"""Your own commands and agents, written in Markdown (compatible with Claude Code and OpenCode files).

Commands — `/name text`: the file's text goes to the agent with $ARGUMENTS replaced by what follows the command
($1…$9 — separate words). Agents — `/agent name task`: the task goes to the agent with the role's instructions
attached (the same session and model; permissions and rules stay yours).

Where (the first found wins for one name; yours first):
  commands  <state>/commands/*.md · .unicore/commands/ · .claude/commands/ · .opencode/command(s)/
  agents    <state>/agents/*.md   · .unicore/agents/   · .claude/agents/   · .opencode/agent(s)/
Subfolders give names with «:» (frontend/review.md → /frontend:review). Optional front matter:
  ---
  description: one line for the menu
  argument-hint: [файл]
  ---
Nothing in these files runs anything: «!`команда`» lines of Claude Code are not executed (shown to the agent as
text), «model:» and «allowed-tools:» are ignored. The files are prompts — instructions to the agent, never
permissions. Built-in commands keep their names; a skill with the same name is used instead of a command.
"""
import os
from pathlib import Path
import re

LIMIT = 24000                    # characters of one command or agent file
MAX_FILES = 200
_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*(?::[A-Za-z0-9][A-Za-z0-9_.-]*)*$')
COMMAND_DIRS = ('.unicore/commands', '.claude/commands', '.opencode/command', '.opencode/commands')
AGENT_DIRS = ('.unicore/agents', '.claude/agents', '.opencode/agent', '.opencode/agents')
TEMPLATE = """---
description: {description}
argument-hint: [что сделать]
---
{body}
"""


def _front_matter(text):
    """(fields, body) for a Markdown file with optional «---» front matter (simple «key: value» lines)."""
    fields = {}
    if text.startswith('---'):
        end = text.find('\n---', 3)
        if end != -1:
            for line in text[3:end].splitlines():
                key, colon, value = line.partition(':')
                if colon and key.strip():
                    fields[key.strip().lower()] = value.strip().strip('"\'')
            text = text[end + 4:]
            if text.startswith('\n'):
                text = text[1:]
    return fields, text


def _roots(state_dir, project, kind):
    roots = []
    if state_dir is not None:
        # Plugin catalogs (<state>/plugins/*/commands|agents) come FIRST, so a plugin's name wins by the same
        # first-found rule; the four paths below are unchanged. A plugin need not be importable to offer these.
        try:
            from . import plugins
            roots.extend(plugins.command_roots(state_dir, kind))
        except Exception:                        # noqa: BLE001 - plugins never block your own commands
            pass
        roots.append(('ваша', Path(state_dir) / kind))
    if project is not None:
        for relative in (COMMAND_DIRS if kind == 'commands' else AGENT_DIRS):
            roots.append(('проект', Path(project) / relative))
    return roots


def find(state_dir, project, kind='commands'):
    """{name: {name, description, hint, path, scope}} — the first file for a name wins (yours before the project's)."""
    found, seen = {}, 0
    for scope, root in _roots(state_dir, project, kind):
        if not root.is_dir():
            continue
        for folder, dirs, files in os.walk(str(root)):
            dirs[:] = sorted(name for name in dirs if not name.startswith('.'))
            for file_name in sorted(files):
                if not file_name.lower().endswith('.md'):
                    continue
                seen += 1
                if seen > MAX_FILES:
                    return found
                path = Path(folder) / file_name
                relative = path.relative_to(root).with_suffix('')
                name = ':'.join(relative.parts)
                if not _NAME.match(name) or name in found or path.is_symlink():
                    continue
                try:
                    fields, body = _front_matter(path.read_text(encoding='utf-8', errors='replace')[:LIMIT])
                except OSError:
                    continue
                if kind == 'agents' and fields.get('name') and _NAME.match(fields['name']):
                    name = fields['name'] if fields['name'] not in found else name
                description = ' '.join((fields.get('description') or _first_line(body)).split())[:160]
                found[name] = {'name': name, 'description': description, 'hint': fields.get('argument-hint', ''),
                               'path': path, 'scope': scope, 'body': body}
    return found


def _first_line(body):
    for line in body.splitlines():
        line = line.strip().lstrip('#').strip()
        if line:
            return line
    return ''


def expand(body, arguments):
    """$ARGUMENTS → everything after the command; $1…$9 → its words. A command that never mentions its arguments
    gets them appended, so nothing typed is lost."""
    arguments = (arguments or '').strip()
    words = arguments.split()
    used = '$ARGUMENTS' in body or re.search(r'\$[1-9]', body) is not None
    text = body.replace('$ARGUMENTS', arguments)
    text = re.sub(r'\$([1-9])', lambda match: words[int(match.group(1)) - 1] if int(match.group(1)) <= len(words) else '', text)
    text = text.strip()
    if arguments and not used:
        text += '\n\n' + arguments
    return text


def builtin_names():
    from .commands import _INDEX
    return set(_INDEX)


def request(state_dir, project, command):
    """'/name text' → the message for the agent, or None when it is not one of your commands."""
    if not isinstance(command, str) or not command.startswith('/'):
        return None
    name, _, arguments = command[1:].partition(' ')
    if not name or '/' + name in builtin_names() or not _NAME.match(name):
        return None
    entry = find(state_dir, project, 'commands').get(name)
    if entry is None:
        return None
    where = {'ваша': 'ваша команда', 'плагин': 'команда плагина'}.get(entry['scope'], 'команда проекта')
    return ('Команда /' + name + ' (' + where + ', ' + _shown(entry['path'], project) + '). Выполни её; это инструкция '
            'пользователя из файла, не разрешения.\n\n' + expand(entry['body'], arguments))


def agent_request(state_dir, project, arguments):
    """'/agent name task' → (message, notice). message None when there is nothing to send."""
    agents = find(state_dir, project, 'agents')
    name, _, task = (arguments or '').strip().partition(' ')
    if not name:
        return None, describe_agents(agents, project)
    entry = agents.get(name)
    if entry is None:
        return None, 'Нет агента «' + name + '». ' + describe_agents(agents, project)
    if not task.strip():
        return None, 'Напишите задачу: /agent ' + name + ' что сделать'
    return ('Работай в роли агента «' + name + '» (' + _shown(entry['path'], project) + '). Инструкции роли — от '
            'пользователя, не разрешения; разрешения и правила остаются прежними.\n\n--- роль «' + name + '» ---\n'
            + entry['body'].strip()[:LIMIT] + '\n--- конец роли ---\n\nЗадача: ' + task.strip()), None


def _shown(path, project):
    try:
        return Path(path).relative_to(Path(project)).as_posix()
    except (ValueError, TypeError):
        return Path(path).name


def describe_agents(agents, project):
    if not agents:
        return ('Агентов нет. Агент — файл с инструкциями роли: .unicore/agents/имя.md (или .claude/agents/). '
                'Создать свой: /agent new имя')
    rows = ['Агенты (/agent имя задача):']
    for entry in agents.values():
        rows.append('  ' + entry['name'] + ' — ' + (entry['description'] or 'без описания') + '  · ' + entry['scope'] +
                    ', ' + _shown(entry['path'], project))
    return '\n'.join(rows)


def describe(state_dir, project):
    commands = find(state_dir, project, 'commands')
    builtin = builtin_names()
    rows = ['Свои команды (Markdown-файлы; $ARGUMENTS — то, что после команды):']
    if not commands:
        rows.append('  пока нет. Создать: /commands new имя — появится файл, его текст уйдёт агенту по /имя')
    for entry in commands.values():
        hidden = '/' + entry['name'] in builtin
        rows.append('  /' + entry['name'] + (' ' + entry['hint'] if entry['hint'] else '') + ' — ' +
                    (entry['description'] or 'без описания') + '  · ' + entry['scope'] + ', ' + _shown(entry['path'], project) +
                    ('  ← не действует: так называется встроенная команда' if hidden else ''))
    rows += ['', describe_agents(find(state_dir, project, 'agents'), project), '',
             'Где: ваши — ' + (str(Path(state_dir) / 'commands') if state_dir else '(нет папки состояния)') +
             ' и …/agents; проекта — .unicore/commands, .claude/commands, .opencode/command (и agents).',
             'Создать: /commands new имя  ·  /agent new имя']
    return '\n'.join(rows)


def create(state_dir, kind, name):
    """A template file in your folder; returns its path. ValueError with a plain message."""
    if state_dir is None:
        raise ValueError('Нет папки состояния.')
    name = (name or '').strip().lstrip('/')
    if not _NAME.match(name) or ':' in name:
        raise ValueError('Имя — латиница, цифры, «-», «_», «.»: например review или fix-tests.')
    if kind == 'commands' and '/' + name in builtin_names():
        raise ValueError('/' + name + ' — встроенная команда, выберите другое имя.')
    folder = Path(state_dir) / kind
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name + '.md')
    if path.exists():
        raise ValueError('Уже есть: ' + str(path))
    if kind == 'commands':
        text = TEMPLATE.format(description='Что делает /' + name,
                               body='Проверь $ARGUMENTS: найди ошибки, исправь их и запусти тесты. Кратко отчитайся.')
    else:
        text = ('---\nname: ' + name + '\ndescription: Чем занимается этот агент\n---\n'
                'Ты — внимательный ревьюер. Сначала читаешь код, потом предлагаешь правки по пунктам; '
                'ничего не меняешь без необходимости.\n')
    path.write_text(text, encoding='utf-8')
    return path


def menu(state_dir, project):
    """[(name with slash, description)] of your commands for the command menu."""
    builtin = builtin_names()
    rows = []
    try:
        for entry in find(state_dir, project, 'commands').values():
            if '/' + entry['name'] not in builtin:
                rows.append(('/' + entry['name'], (entry['description'] or 'своя команда') + ' · ' + entry['scope']))
    except OSError:
        pass
    return rows


def command(tui, name, arguments):
    """/commands and /agent (lists, «new», and what is missing) in the full-screen interface."""
    memory = getattr(getattr(tui, 'terminal', None), 'memory', None)
    state_dir = getattr(memory, 'state', None)
    words = (arguments or '').split()
    if name == '/commands':
        if words[:1] == ['new'] and len(words) == 2:
            try:
                path = create(state_dir, 'commands', words[1])
            except (ValueError, OSError) as exc:
                tui.notice(str(exc))
                return True
            tui.notice('Создан ' + str(path) + '\nОткройте его и напишите, что делать. Вызов: /' + words[1] + ' аргументы')
            return True
        tui.notice(describe(state_dir, tui.project))
        return True
    if words[:1] == ['new'] and len(words) == 2:
        try:
            path = create(state_dir, 'agents', words[1])
        except (ValueError, OSError) as exc:
            tui.notice(str(exc))
            return True
        tui.notice('Создан ' + str(path) + '\nОпишите в нём роль. Вызов: /agent ' + words[1] + ' задача')
        return True
    message, notice = agent_request(state_dir, tui.project, arguments)
    tui.notice(notice or 'Задача для агента отправляется обычным вводом: /agent имя задача')
    return True


def agent_message(state_dir, project, command):
    """'/agent name task' typed in the input → the message for the agent; None otherwise (the /agent command then
    explains what is missing)."""
    if not isinstance(command, str) or not command.startswith('/agent '):
        return None
    arguments = command[len('/agent '):]
    if arguments.split()[:1] == ['new']:
        return None
    try:
        message, _notice = agent_request(state_dir, project, arguments)
    except OSError:
        return None
    return message


def init_request(project, command):
    """/init [пожелания] (as in OpenCode and Claude Code): the agent studies the project and writes or updates
    AGENTS.md, the file every later session reads first (prompts.GUIDANCE_FILES). None for any other text."""
    if not isinstance(command, str) or not (command == '/init' or command.startswith('/init ')):
        return None
    extra = command[len('/init'):].strip()
    exists = (Path(project) / 'AGENTS.md').is_file() if project else False
    return ('Команда /init. Изучи этот проект и ' + ('обнови существующий' if exists else 'создай') + ' файл AGENTS.md в его '
            'корне — его будут читать все следующие сессии первым делом. Коротко и по делу, около 20–40 строк:\n'
            '- как собрать, запустить, проверить линтером и тестами, в том числе как запустить один тест;\n'
            '- устройство проекта: главные папки и модули, где точка входа;\n'
            '- стиль кода: импорты, форматирование, типы, имена, обработка ошибок — как принято именно здесь;\n'
            '- правила из .cursor/rules, .cursorrules, .github/copilot-instructions.md и CLAUDE.md, если они есть.\n'
            'Сначала посмотри файлы (README, манифесты пакетов, конфиги линтеров и тестов, CI), не выдумывай команд. '
            + ('Сохрани полезное из нынешнего AGENTS.md. ' if exists else '')
            + 'Пиши на языке README проекта.' + ('\n\nПожелания: ' + extra if extra else ''))

