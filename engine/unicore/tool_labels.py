"""Short, human labels for the main agent's tool steps shown inline in the dialogue."""
import re
import json

from .terminal_ui import clean

_NAMES = {
    'read_file': 'Чтение', 'read_file_chunk': 'Чтение', 'list_files': 'Список файлов', 'search_files': 'Поиск',
    'edit_file': 'Правка', 'write_file': 'Новый файл', 'run_command': 'Команда', 'read_tool_history': 'История',
    'delegate': 'Поручение исполнителю', 'verify_child': 'Проверка исполнителя', 'update_plan': 'План',
    'delegate_tasks': 'Раздача задач', 'inspect_child': 'Разбор результата исполнителя',
    'recommend_execution_mode': 'Предложение режима', 'ask_user': 'Вопрос вам',
    'memory': 'Память', 'memory_search': 'Поиск в памяти', 'skill_view': 'Скилл', 'skill_manage': 'Скилл',
    'integrate_child': 'Интеграция изменений исполнителя', 'session_search': 'Прошлые сессии',
    'self_rules': 'Свои правила', 'ask_user_model': 'Что я знаю о вас', 'user_model_update': 'Понял о вас', 'propose_self_change': 'Предложение правки [unicore]',
    'unicore_help': 'Справка [unicore]', 'multi_edit': 'Правка', 'web_fetch': 'Веб-страница', 'web_search': 'Поиск в сети',
    'start_command': 'Фоновая команда', 'command_output': 'Вывод фоновой команды', 'stop_command': 'Остановка фоновой команды',
}


def _command_caution(args):
    """Why this command is asked about even in YOLO+ (permission_modes.command_question), as a line of the card."""
    try:
        from .permission_modes import question_in_yolo
        reason = question_in_yolo(args)
        from .secure import check_command, is_on, _command_line
        level, why = check_command(_command_line(args)) if is_on() else ('', '')
    except Exception:  # noqa: BLE001 - the card is shown without the extra line
        reason, level, why = '', '', ''
    if level:
        return '\nSECURE спрашивает об этом: ' + why + '.'
    return ('\nYOLO спрашивает об этом: ' + reason + '.') if reason else ''


def _mcp(name):
    """('server', 'tool') for an MCP tool name mcp__<server>__<tool>, else None."""
    if not isinstance(name, str) or not name.startswith('mcp__'):
        return None
    server, _, tool = name[5:].partition('__')
    return (server, tool) if server and tool else None


def _short(value, limit):
    text = ' '.join(clean(str(value)).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def intent_line(name, arguments):
    """(line for the dialogue, short label for the activity indicator)."""
    name = name if isinstance(name, str) else 'tool'
    label = _NAMES.get(name, name)
    args = arguments if isinstance(arguments, dict) else {}
    detail = ''
    mcp = _mcp(name)
    if mcp is not None:
        label = 'MCP ' + mcp[0] + ' · ' + mcp[1]
        detail = json.dumps(args, ensure_ascii=False)[:200] if args else ''
    elif name in ('run_command', 'start_command') and isinstance(args.get('argv'), list):
        words = [str(part) for part in args['argv']]
        if words and ('/' in words[0] or '\\' in words[0]) and len(words[0]) > 24:
            words[0] = re.split(r'[\\/]', words[0])[-1] or words[0]   # …/.venv/bin/python → python (the card shows it all)
        detail = ' '.join(words)
    elif name == 'update_plan' and isinstance(args.get('steps'), list):
        steps = [step for step in args['steps'] if isinstance(step, dict)]
        current = next((step.get('text') for step in steps if step.get('status') == 'in_progress'), '')
        detail = str(sum(step.get('status') == 'done' for step in steps)) + '/' + str(len(steps)) + (' · ' + str(current) if current else '')
    elif name == 'self_rules':
        verb = {'add': 'добавил', 'patch': 'исправил', 'remove': 'убрал'}.get(args.get('action'), str(args.get('action')))
        detail = verb + ': ' + str(args.get('content') or args.get('old_text') or '')
    elif name == 'propose_self_change':
        detail = 'записано для вас · ' + str(args.get('title', ''))
    elif name == 'ask_user_model':
        detail = '«' + str(args.get('question', '')) + '»'
    elif name == 'user_model_update':
        detail = str(args.get('action', '')) + ': ' + str(args.get('statement') or args.get('id') or '')
    elif name == 'session_search':
        detail = 'ищу «' + str(args.get('query', '')) + '»'
    elif name == 'web_search':
        detail = '«' + str(args.get('query', '')) + '»'
    elif name == 'web_fetch':
        detail = str(args.get('url', ''))
    elif name in ('command_output', 'stop_command'):
        detail = str(args.get('job_id', 'все'))
    elif name == 'search_files':
        detail = '«' + str(args.get('query', args.get('text', ''))) + '»' + (' в ' + str(args['path']) if args.get('path') else '')
    elif args.get('path') is not None:
        detail = str(args['path'])
        if name == 'write_file' and isinstance(args.get('content'), str):
            detail += ' · ' + str(len(args['content'].encode('utf-8'))) + ' Б'
            if args.get('overwrite') is True:
                label = 'Перезапись файла'
        elif name == 'edit_file' and args.get('replace_all') is True:
            detail += ' · все вхождения'
        elif name == 'multi_edit' and isinstance(args.get('edits'), list):
            detail += ' · правок: ' + str(len(args['edits']))
    elif name == 'memory':
        verb = {'add': 'запомнил', 'patch': 'исправил', 'remove': 'забыл'}.get(args.get('action'), str(args.get('action')))
        where = 'о вас' if args.get('target') == 'user' else 'о проекте'
        detail = verb + ' ' + where + ': ' + str(args.get('content') or args.get('old_text') or '')
    elif name == 'skill_view':
        detail = 'читаю ' + str(args.get('name', '')) + (' · ' + str(args['file']) if args.get('file') else '')
    elif name == 'skill_manage':
        verb = {'create': 'сохранил новый', 'patch': 'улучшил', 'delete': 'удалил'}.get(args.get('action'), str(args.get('action')))
        detail = verb + ' · ' + str(args.get('name', ''))
    elif name == 'ask_user':
        from .questions import summary
        detail = summary(args, None)
    elif name == 'recommend_execution_mode':
        detail = ('Workflow' if args.get('target') == 'multi' else 'один агент') + (' · ' + str(args['reason']) if args.get('reason') else '')
    elif name == 'delegate_tasks' and isinstance(args.get('tasks'), list):
        goals = [str(task.get('lane') or task.get('goal', '')) for task in args['tasks'] if isinstance(task, dict)]
        detail = str(len(goals)) + ' исполн.' + (' · ' + '; '.join(goals) if goals else '')
    elif name in ('inspect_child', 'verify_child', 'integrate_child') and args.get('session_id'):
        detail = str(args['session_id'])[:8]
    elif args.get('goal'):
        detail = str(args['goal'])
    line = label + (' · ' + _short(detail, 90) if detail else '')
    return line, _short(label + (' ' + detail if detail else ''), 40)


# Refusals whose English text says nothing to the person at the keyboard: what it means and what to do.
_EXPLAINED = (
    ('Working snapshot metadata verification is unavailable',
     'проверка атрибутов проекта недоступна. Интеграция остановлена.'),
    ('not a git repository', 'проект не git-репозиторий: исполнителям нужен git (git init и первый коммит)'),
    ('Multi недоступен', 'режим multi не включён в этом запуске'),
    ('Ultra project must be the Git worktree root',
     'папка проекта — не корень git-репозитория: Workflow работает только из корня (/doctor покажет, где корень)'),
    ('Ultra requires a clean parent worktree',
     'в проекте есть незакоммиченные файлы: Workflow начинает с чистого коммита (сделайте коммит)'),
)


# What a failed step means for the person at the keyboard (the model still gets the exact English text).
_CODES = {
    'already_exists': 'файл уже есть — нужна перезапись или другое имя',
    'not_found': 'не найдено', 'no_match': 'фрагмент для замены не найден в файле',
    'non_unique_match': 'фрагмент встречается в файле несколько раз',
    'permission_denied': 'не разрешено', 'cancelled': 'остановлено',
    'invalid_path': 'путь вне проекта или недопустим', 'outside_root': 'путь ведёт за пределы проекта',
    'binary_file': 'файл не текстовый', 'not_file': 'это не обычный файл', 'file_too_large': 'файл больше 1 МиБ',
    'file_changed': 'файл изменился во время правки', 'scan_limit': 'слишком много файлов — нужен путь уже',
    'invalid_arguments': 'неверные параметры вызова', 'unknown_tool': 'нет такого инструмента',
    'timeout': 'превышено время', 'memory_full': 'память заполнена — агент объединит записи',
    'refused': 'не сохранено: похоже на секрет или попытку переписать правила',
    'exists': 'уже есть — агент улучшит существующий', 'read_only': 'скилл проекта только для чтения',
    'awaiting_person': 'отложено до вашего ответа про Workflow',
    'mcp_outcome_unknown': 'MCP-сервер не ответил — исход неизвестен, повтора не было',
    'mcp_unavailable': 'MCP-сервер недоступен', 'mcp_server_error': 'ошибка MCP-сервера',
    'mcp_tool_error': 'инструмент MCP сообщил об ошибке',
    'plan_mode': 'режим плана: только чтение', 'blocked_address': 'адрес в локальной сети — запрещено',
    'binary_content': 'не текст — не загружено', 'http_error': 'сайт ответил ошибкой', 'network_error': 'сеть недоступна',
    'dns_failed': 'адрес не найден', 'invalid_url': 'неверный адрес', 'search_unavailable': 'поиск недоступен',
    'unknown_job': 'нет такой фоновой команды', 'job_limit': 'слишком много фоновых команд',
}


# Operating-system errors ("[Errno 2] No such file or directory: 'x'") in plain Russian, by errno name.
_OS_ERRORS = {
    'ENOENT': 'нет такого файла или папки', 'EACCES': 'нет доступа', 'EPERM': 'операция не разрешена системой',
    'EISDIR': 'это папка, а не файл', 'ENOTDIR': 'часть пути — не папка', 'EEXIST': 'уже существует',
    'ENOTEMPTY': 'папка не пуста', 'ENOSPC': 'нет места на диске', 'EDQUOT': 'превышена квота диска',
    'EROFS': 'диск только для чтения', 'ENAMETOOLONG': 'слишком длинное имя', 'ELOOP': 'символические ссылки зациклены',
    'EBUSY': 'файл занят', 'ETXTBSY': 'файл занят', 'EMFILE': 'открыто слишком много файлов',
    'ENFILE': 'открыто слишком много файлов', 'EXDEV': 'нельзя перенести между дисками', 'EINVAL': 'недопустимый аргумент',
    'EIO': 'ошибка ввода-вывода', 'ENOMEM': 'не хватает памяти', 'EFBIG': 'файл слишком большой',
    'ETIMEDOUT': 'превышено время ожидания', 'ECONNREFUSED': 'соединение отклонено', 'ECONNRESET': 'соединение сброшено',
    'EPIPE': 'соединение закрыто', 'EAGAIN': 'ресурс временно недоступен', 'ENOEXEC': 'файл нельзя запустить',
    'E2BIG': 'слишком длинная команда', 'EHOSTUNREACH': 'узел недоступен', 'ENETUNREACH': 'сеть недоступна',
}
_OS_TEXT = (                     # the same errors without an errno number
    ('No such file or directory', 'ENOENT'), ('Permission denied', 'EACCES'), ('Is a directory', 'EISDIR'),
    ('Not a directory', 'ENOTDIR'), ('File exists', 'EEXIST'), ('Operation not permitted', 'EPERM'),
    ('Directory not empty', 'ENOTEMPTY'), ('No space left on device', 'ENOSPC'), ('Read-only file system', 'EROFS'),
    ('File name too long', 'ENAMETOOLONG'),
)


def os_error_text(message):
    """A short Russian meaning of an OS error message, or None when it is not one."""
    import errno
    import re
    text = str(message)
    match = re.search(r'\[(?:Errno|WinError) (\d+)\]', text)
    if match:
        name = errno.errorcode.get(int(match.group(1)))
        if name in _OS_ERRORS:
            return _OS_ERRORS[name]
    for needle, name in _OS_TEXT:
        if needle in text:
            return _OS_ERRORS[name]
    if "codec can't decode" in text:
        return 'файл не в кодировке UTF-8'
    if match:
        return 'системная ошибка: ' + _short(re.sub(r'^.*?\] ', '', text).split(':')[0], 50)
    return None


def result_mark(result):
    """' ✓' or ' ✗ причина' from a tool result string (JSON or text); never the full output."""
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return ' ✓'
    if isinstance(data, dict):
        if data.get('ok') is False or 'error' in data and data.get('ok') is not True:
            error = data.get('error')
            code = error.get('code') if isinstance(error, dict) else None
            if isinstance(error, dict):
                error = error.get('message') or error.get('code')
            if code == 'non_unique_match' and '(found 0)' in str(error):
                code = 'no_match'                      # "must occur exactly once (found 0)" is a miss, not a duplicate
            if code in _CODES:
                return ' ✗ ' + _CODES[code]
            for needle, meaning in _EXPLAINED:
                if needle in str(error):
                    return ' ✗ ' + meaning
            meaning = os_error_text(error or '')
            if meaning:
                return ' ✗ ' + meaning
            return ' ✗ ' + _short(error or 'ошибка', 70)
        if data.get('status') == 'backgrounded':
            return ' ✓ в фоне · ' + str(data.get('job_id') or '')
        if isinstance(data.get('exit_code'), int) and data['exit_code'] != 0:
            return ' ✗ код ' + str(data['exit_code'])
        if 'diagnostics' in data:
            from .diagnostics import step_suffix
            return ' ✓' + step_suffix(data)            # «· 2 ошибки» / «· без ошибок» after a write
    return ' ✓'


def _diff(before, after, limit=60):
    """A compact line diff: '- ' removed, '+ ' added, '  ' context. Display only."""
    import difflib
    old, new = before.splitlines(), after.splitlines()
    rows, added, removed = [], 0, 0
    for group in difflib.SequenceMatcher(None, old, new, autojunk=False).get_grouped_opcodes(2):
        if rows:
            rows.append('  ⋯')
        for tag, i1, i2, j1, j2 in group:
            if tag == 'equal':
                rows += ['  ' + line for line in old[i1:i2]]
                continue
            removed += i2 - i1
            added += j2 - j1
            rows += ['- ' + line for line in old[i1:i2]] + ['+ ' + line for line in new[j1:j2]]
    rows = [clean(row)[:200] for row in rows]
    if len(rows) > limit:
        rows = rows[:limit] + ['  ⋯ ещё ' + str(len(rows) - limit) + ' строк diff; полный текст ниже в аргументах']
    return '+' + str(added) + ' −' + str(removed) + ' строк', '\n'.join(rows)


def approval_summary(name, preview, current=None):
    """One plain sentence (and a diff for edits) on top of the exact arguments, which stay below unchanged.
    `current` is the existing file text for a whole-file overwrite, when the caller could read it."""
    try:
        args = json.loads(preview) if isinstance(preview, str) else {}
    except ValueError:
        args = {}
    args = args if isinstance(args, dict) else {}
    if name == 'write_file':
        content = args.get('content') if isinstance(args.get('content'), str) else ''
        size = str(len(content.encode('utf-8'))) + ' Б'
        if args.get('overwrite') is True:
            if isinstance(current, str):
                stats, body = _diff(current, content)
                return ('ПЕРЕЗАПИСАТЬ существующий файл ' + _short(args.get('path', '?'), 80) + ' целиком (' + size + ', ' + stats + ').'
                        + ('\n─ изменения ─\n' + body if body else '\nСодержимое не меняется.'))
            head = '\n'.join(content.splitlines()[:8])
            return ('ПЕРЕЗАПИСАТЬ существующий файл ' + _short(args.get('path', '?'), 80) + ' целиком (' + size + '). '
                    'Прежнее содержимое показать не удалось.'
                    + ('\n─ новое содержимое ─\n' + clean(head)[:800] if head else ''))
        head = '\n'.join(content.splitlines()[:8])
        return ('Создать новый файл ' + _short(args.get('path', '?'), 80) + ' (' + size + ').'
                + ('\n─ начало содержимого ─\n' + clean(head)[:800] if head else ''))
    if name == 'edit_file':
        old, new = args.get('old_text'), args.get('new_text')
        scope = 'заменить ВСЕ вхождения фрагмента' if args.get('replace_all') is True else 'заменить один фрагмент'
        if isinstance(old, str) and isinstance(new, str):
            stats, body = _diff(old, new)
            return 'Изменить файл ' + _short(args.get('path', '?'), 80) + ': ' + scope + ' (' + stats + ').\n─ изменения ─\n' + body
        return 'Изменить файл ' + _short(args.get('path', '?'), 80) + ': ' + scope + '.'
    if name == 'user_hook':
        from .hooks import approval_text
        return approval_text(args)
    if name in ('run_command', 'start_command'):
        argv = args.get('argv') if isinstance(args.get('argv'), list) else []
        return (('Запустить в фоне' if name == 'start_command' else 'Выполнить') + ' на этом компьютере: '
                + _short(' '.join(map(str, argv)), 160)
                + '\nКоманда работает с правами вашего пользователя, без песочницы.'
                + _command_caution(args)
                + ('\nОна продолжит работать после ответа, пока не завершится, её не остановят или не закроется [unicore].'
                   if name == 'start_command' else ''))
    if name == 'claude_code_permission':
        return (clean(str(args.get('request', 'Claude Code просит разрешение.')))[:1600]
                + '\nClaude Code работает в частной копии проекта; изменения переносятся только после просмотра.')
    mcp = _mcp(name)
    if mcp is not None:
        return ('Вызвать инструмент «' + _short(mcp[1], 60) + '» MCP-сервера «' + _short(mcp[0], 40) + '».'
                '\nСервер — внешняя программа: что она сделает, не ограничено проектом и не отменяется /undo.'
                '\nПолные аргументы ниже. Без вопроса: /mcp allow ' + _short(mcp[0], 40) + ' [инструмент].')
    if name == 'multi_edit':
        edits = [item for item in args.get('edits', []) if isinstance(item, dict)] if isinstance(args.get('edits'), list) else []
        count = str(len(edits))
        every = sum(item.get('replace_all') is True for item in edits)
        scope = 'правок: ' + count + (' (из них «все вхождения»: ' + str(every) + ')' if every else '')
        if isinstance(current, str):
            from .tools import apply_edits
            try:
                after = apply_edits(current, edits)[0]
            except Exception as exc:  # noqa: BLE001 - the tool itself will refuse it the same way
                return ('Изменить файл ' + _short(args.get('path', '?'), 80) + ': ' + scope + '.\nПравка не применится: '
                        + _short(str(exc), 160) + ' Файл не изменится.')
            stats, body = _diff(current, after)
            return 'Изменить файл ' + _short(args.get('path', '?'), 80) + ' за один раз: ' + scope + ' (' + stats + ').\n─ изменения ─\n' + body
        rows = []
        for number, item in enumerate(edits, 1):
            old, new = item.get('old_text'), item.get('new_text')
            if isinstance(old, str) and isinstance(new, str):
                rows.append('─ правка ' + str(number) + ' ─\n' + _diff(old, new, 20)[1])
        return 'Изменить файл ' + _short(args.get('path', '?'), 80) + ' за один раз: ' + scope + '.\n' + '\n'.join(rows)
    if name == 'web_fetch':
        return ('Загрузить из интернета: ' + _short(args.get('url', '?'), 200)
                + '\nАдрес и время запроса увидит сайт; содержимое — недоверенные данные.')
    if name == 'web_search':
        return ('Искать в интернете: «' + _short(args.get('query', ''), 200) + '»'
                + '\nЗапрос уйдёт поисковому сервису; результаты — недоверенные данные.')
    return 'Действие: ' + _NAMES.get(name, name if isinstance(name, str) else 'инструмент') + '.'


# A turn that used all its model steps is saved, not failed: one short answer continues it.
CONTINUE_WORD = 'продолжай'
TURN_LIMIT_NOTICE = ('Достигнут предел шагов за одну задачу ({}). Работа сохранена. '
                     'Enter — «' + CONTINUE_WORD + '», и агент продолжит с того же места.')


# The action journal in words (/recover); the stored value stays in brackets for support.
JOURNAL_STATES = {'prepared': 'подготовлено, не начато', 'started': 'начато, исход неизвестен',
                  'completed': 'завершено', 'unknown_acknowledged': 'исход признан неизвестным',
                  'not_executed': 'закрыто без исполнения', 'discarded': 'закрыто без исполнения'}
JOURNAL_KINDS = {'provider': 'запрос к модели', 'tool': 'инструмент', 'custom': 'расширение', 'native': 'служебное действие'}


def journal_word(value, table):
    value = str(value)
    word = table.get(value)
    return word + ' (' + value + ')' if word else value
