"""What [unicore] knows about itself: its commands, keys and how-tos, as a read-only tool.

Questions such as «как восстановить старую сессию?» are about this tool, not about the project. Without this
the agent searched the project's files and answered with git advice. The tool reads the live command table, so
the answer always matches the build the person is running.
"""
import json
import re

TOOL = 'unicore_help'

# Short how-tos for the questions people actually ask; command names must exist in commands.COMMANDS.
TOPICS = {
    'updates': ('Обновления. [unicore] проверяет новую версию на GitHub при каждом запуске и показывает полосу «ОБНОВЛЕНИЕ». '
                '/check-update — проверить сейчас, /update — скачать, проверить и включить при следующем запуске, '
                '/git-update — состояние, настройка (setup) и откат (rollback). Память, скиллы, правила агента, сессии и '
                'бэкапы лежат в папке state и при обновлении не меняются; правки собственного кода агента после '
                'обновления переносятся на новую версию сами (если не подошли — остаются предложением в /self patch).'),
    'sessions': ('Сессии. Все разговоры сохраняются сами. /sessions — список сессий этого проекта: выберите и '
                 'нажмите Enter, чтобы продолжить старую. /new — новая сессия (прежняя остаётся). '
                 '/history <слова> — поиск по прошлым сессиям. /import — перенести разговор из Claude Code, Codex, '
                 'OpenCode или Hermes; /import memory — их память и правила. /recover — незавершённые действия '
                 'после сбоя (без автоматического повтора).'),
    'modes': ('Режимы разрешений: /default (спрашивает каждую запись и команду), /yolo (правки без вопросов), '
              '/yolo+ (правки и команды без вопросов), /plan (только чтение). Shift+Tab или щелчок по плашке внизу '
              'слева — сменить. Режим меняет только человек.'),
    'office': ('Workflow: /mode pro — агент сам решает, когда звать исполнителей (разведка, реализация, проверка); '
               '/mode multi — исполнители доступны; /mode single — один агент. Исполнители работают в отдельных '
               'копиях проекта, изменения переносятся после проверки.'),
    'memory': ('Память: /memory — что агент помнит о вас и о проекте (clear user|project, review on|off); '
               '/skills — скиллы, /<скилл> задача — выполнить по скиллу; /self — свои правила агента (undo, off); перед каждым самоулучшением агент делает бэкап: /self backups — список, /self rollback — откатить; '
               'агент учится сам после задач и после ваших поправок. /self measure on — каждое новое правило или скилл '
               'проверяется на задачах бенчмарка и откатывается, если стало хуже; /self verify — проверить сейчас. '
               '/bench — бенчмарк из 20 задач во временных копиях (итог таблицей, сравнение с прошлым), /bench last — последний.'),
    'me': ('О вас: /me — что агент понял о вас сам из ваших слов в разговорах (с цитатой, датой и уверенностью); '
           '/me forget <номер или текст> — «это не про меня»: удалить и больше не выводить из тех же слов; '
           '/me off, /me on, /me clear. Явное «запомни» хранится в /memory и всегда важнее выводов.'),
    'context': ('Контекст: вверху «контекст N%». /compact — сжать историю сейчас, /compact at 70 — порог '
                'автосжатия. /thoughts (F7) — сводки о работе каждые 15 минут.'),
    'models': ('Модели: /models или F4 (или щелчок по имени модели вверху) — окно выбора: '
               'OpenAI (кнопка «Настроить OpenAI», ключ хранится в связке ключей), свой OpenAI-совместимый сервер, локальные модели; своя модель в облаке — HOST. '
               'Выбор модели начинает новую сессию этого проекта и переносит разговор; прежняя сессия сохраняется. '
               'В сессии HOST модель выбирается в HOST. /models status — технические подробности.'),
    'tools': ('Инструменты. Веб-поиск и загрузка страниц — встроенные инструменты агента (web_search, web_fetch), '
              'они не связаны с MCP; в YOLO+ идут без вопросов. /mcp — подключённые внешние MCP-серверы (trust, '
              'allow, restart). /undo — откатить правки последнего хода. F2 — тема. /help — все команды.'),
}


def _commands():
    from .commands import COMMANDS
    return [{'command': spec.name, 'aliases': list(spec.aliases), 'what': spec.description} for spec in COMMANDS]


def _keys():
    try:
        from .view_ui import KEYS_HELP
        return ' '.join(KEYS_HELP.split())[:1500]
    except Exception:  # noqa: BLE001 - keys are a nicety
        return ''


def _only_real(text, names):
    """Drop sentences that name a command this build doesn't have (a stream not merged, a renamed command)."""
    keep = []
    for sentence in re.split(r'(?<=[.;])\s+', text):
        mentioned = re.findall(r'(?<![\w/])/[a-z+-]+', sentence)
        if all(command in names for command in mentioned):
            keep.append(sentence)
    return ' '.join(keep)


def answer(args):
    topic = str((args or {}).get('topic') or '').strip().lower()
    known = {name for name in TOPICS}
    commands = _commands()
    names = {item['command'] for item in commands} | {alias for item in commands for alias in item['aliases']}
    result = {'ok': True, 'about': '[unicore] itself (this tool), not the project',
              'topics': {name: _only_real(text, names) for name, text in TOPICS.items()
                         if not topic or topic not in known or name == topic}}
    if not topic or topic not in known:
        result['commands'] = commands
        result['keys'] = _keys()
    # Only the commands this build really has are mentioned as available.
    result['available'] = sorted(names)
    return json.dumps(result, ensure_ascii=False)


SCHEMA = {'type': 'function', 'function': {
    'name': TOOL,
    'description': ('How [unicore] (this coding assistant) itself works: its slash commands, keys and how-tos for '
                    'sessions, permission modes, office, memory, context, models and tools. Use it for questions about '
                    '[unicore] (e.g. how to resume an old session) instead of searching the project.'),
    'parameters': {'type': 'object', 'properties': {
        'topic': {'type': 'string', 'enum': sorted(TOPICS) + ['all']}},
        'additionalProperties': False}}}


def register(executor):
    executor.add_tool(SCHEMA, answer)
