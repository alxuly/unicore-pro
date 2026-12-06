"""Local command metadata and parsing. Discovery never initializes a provider.

Names are case sensitive. Leading Unicode whitespace is ignored; the first
whitespace-delimited slash token is ALWAYS local, even when unknown. Task text
starting with a path should use prose, e.g. 'Inspect /path'.
"""
from dataclasses import dataclass


class LocalCommandError(ValueError):
    pass


@dataclass(frozen=True)
class CommandContext:
    surface: str = 'tui'
    session: bool = False
    busy: bool = False
    modal: bool = False
    managed: bool = False
    goal_available: bool = False
    unresolved: bool = False
    office_draft: bool = False


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    aliases: tuple = ()
    arguments: bool = False
    suggestions: tuple = ()
    session: bool = False
    busy_allowed: bool = False
    plain: bool = True
    side_effect: str = 'view'

    @property
    def handler_id(self):
        return self.name[1:].replace('-', '_')

    def unavailable(self, context, arguments=''):
        if context.modal:
            return 'Сначала закройте диалог или ответьте на подтверждение'
        if self.name == '/draft' and (context.surface != 'tui' or (context.managed and not context.office_draft)):
            return 'Черновики доступны в обычной или подтверждённой основной Office-сессии полноэкранного режима; ничего не отправлено.'
        if self.name == '/drafts' and (context.surface != 'tui' or context.managed):
            return 'Полка копий доступна только в обычной основной полноэкранной сессии; это не очередь.'
        if self.name == '/rename' and (context.surface != 'tui' or context.managed):
            return 'Имя меняется только в обычной основной полноэкранной сессии; ничего не отправлено.'
        if self.name == '/export' and (context.surface != 'tui' or context.managed):
            return 'Экспорт доступен только в обычной активной полноэкранной сессии; ничего не записано.'
        if self.name == '/context' and context.surface != 'tui':
            return 'Просмотр контекста доступен только в активной полноэкранной сессии --tui; ничего не отправлено.'
        if self.name == '/stop' and context.surface != 'tui':
            return 'Нет активной фоновой задачи в этом режиме. /stop доступна только в полноэкранном --tui; ничего не запущено.'
        if context.busy and not self.busy_allowed and not ((self.name == '/import' and arguments == 'clear') or (self.name == '/goal' and arguments in ('', 'status', 'stop'))):
            return 'Дождитесь завершения или остановите задачу Ctrl-C'
        if self.session and not context.session:
            return 'Команда недоступна. Нужна активная сессия'
        if self.name == '/goal' and context.surface != 'tui' and arguments.split()[:1] in (['run'], ['stop']):
            return 'Ограниченный запуск и остановка доступны в полноэкранном --tui'
        if self.name == '/goal' and not context.goal_available:
            return 'Цели недоступны для этого исполнителя'
        if context.managed and self.name in ('/projects', '/host', '/claude'):
            return 'Проект и внешний маршрут закреплены управляемой сессией'
        if context.surface == 'plain' and not self.plain:
            return 'Эта команда требует полноэкранного --tui'
        if self.name == '/clear' and context.unresolved:
            return 'Сначала просмотрите незавершённое действие в /recover; сообщения сохранены'
        return ''


COMMANDS = (
    CommandSpec('/help', 'Команды, описания и доступность', busy_allowed=True),
    CommandSpec('/stop', 'Запросить остановку текущей задачи; не отменяет внешние эффекты', busy_allowed=True, plain=False, side_effect='cancel'),
    CommandSpec('/draft', 'Локальный черновик и неизвестный исход отправки; без запуска', session=True, plain=False),
    CommandSpec('/drafts', 'Полка из 8 локальных копий ввода: сохранить и вернуть; ничего не отправляет', session=True, plain=False, side_effect='local-file'),
    CommandSpec('/diff', 'Что изменилось с последнего коммита: файлы и правки; /diff путь — один файл', arguments=True, session=True, plain=False, side_effect='local-preview'),
    CommandSpec('/editor', 'Текущий ввод во внешней программе: явный запуск и возврат, не отправка', session=True, plain=False, side_effect='external-editor'),
    CommandSpec('/rename', 'Имя текущей сессии: локально, без отправки модели', session=True, plain=False, side_effect='session-label'),
    CommandSpec('/export', 'Предпросмотр сохранённых текстов и явное сохранение нового файла', session=True, plain=False, side_effect='local-file'),
    CommandSpec('/context', 'Сохранённая история и ожидающий контекст; не точный prompt', session=True, plain=False),
    CommandSpec('/compact', 'Сжатие истории: состояние, сжать сейчас, порог автосжатия', aliases=('/summarize',), arguments=True, suggestions=('now', 'at 70', 'at off', 'keep 2'), session=True, busy_allowed=True, side_effect='local-setting'),
    CommandSpec('/autocompact', 'Порог автосжатия: /autocompact 90% · off · без аргумента — показать', arguments=True, suggestions=('90%', '80%', 'off'), session=True, busy_allowed=True, side_effect='local-setting'),
    CommandSpec('/status', 'Сессия, модель и фактическое состояние', busy_allowed=True),
    CommandSpec('/resume', 'Продолжить прошлую сессию (последнюю; /resume текст — поиск)', aliases=('/continue',), arguments=True, plain=False),
    CommandSpec('/sessions', 'Сессии проекта: поиск по SID/имени во всём проекте', busy_allowed=True, plain=False),
    CommandSpec('/new', 'Новая сессия в текущем проекте; прежняя сохранена; Ask и Single', session=True, plain=False, side_effect='session'),
    CommandSpec('/clear', 'Очистить только экран; история и контекст сохраняются', side_effect='viewport'),
    CommandSpec('/expand', 'Развернуть или свернуть всё вложенное в диалоге: мысли, шаги, длинные правки (кнопка вверху)', aliases=('/развернуть',), busy_allowed=True, plain=False, side_effect='viewport'),
    CommandSpec('/effort', 'Глубина рассуждений основного агента: что поддерживает модель', arguments=True, suggestions=('status', 'default'), busy_allowed=True),
    CommandSpec('/secure', 'SECURE: модель без отказов не ломает компьютер — опасное запрещено, установка и скачивание спрашивают всегда, промпт-инъекции помечены', arguments=True, suggestions=('on', 'off', 'pro', 'pro off'), busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/think', 'Сколько модель размышляет (свой сервер llama.cpp): off, low, high, xhigh — из шаблона модели; server — как на сервере', aliases=('/размышления',), arguments=True, suggestions=('off', 'low', 'high', 'xhigh', 'server'), busy_allowed=True, side_effect='local-setting'),
    CommandSpec('/temperature', 'Температура ответов: число 0–2 (меньше — точнее, больше — живее), auto — агент выбирает по ситуации, model — как у модели', aliases=('/temp', '/температура'), arguments=True, suggestions=('auto', 'model', '0.2', '0.5', '0.8'), busy_allowed=True, side_effect='local-setting'),
    CommandSpec('/remote', 'С телефона: открыть [unicore] этого компьютера своим устройствам через Tailscale; подключённые устройства · revoke N', arguments=True, suggestions=('revoke ',), busy_allowed=True, plain=False, side_effect='view'),
    CommandSpec('/extreme', 'EXTREME: максимум от модели без раздувания — чистый контекст, раннее сжатие, память рядом, разбор каждого хода, экономная работа', arguments=True, suggestions=('on', 'off'), busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/rage', 'RAGE: всё, что может модель — максимальный ответ, долгое ожидание, до 120 шагов, строгая проверка своей работы', arguments=True, suggestions=('on', 'off'), busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/ragegoal', 'Цель до конца: уточняющие вопросы, потом работа в RAGE, пока проверка не скажет «цель достигнута»; stop · continue', arguments=True, suggestions=('status', 'stop', 'continue'), session=True, plain=False),
    CommandSpec('/goal', 'Цель и явный ограниченный запуск одной задачи', arguments=True, suggestions=('status', 'set ', 'clear', 'run', 'stop'), session=True, side_effect='session-goal'),
    CommandSpec('/autotemp', 'Подобрать температуру под модель: короткие задачи с одним верным ответом при 0.1–1.0, лучшая ставится сама · status — прошлый подбор, stop', aliases=('/автотемп',), arguments=True, suggestions=('status', 'stop'), busy_allowed=True, side_effect='local-setting'),
    CommandSpec('/theme', 'Тема интерфейса', aliases=('/themes',), arguments=True, busy_allowed=True, suggestions=('unicore', 'onyx', 'grey', 'matrix', 'graphite', 'cosmos', 'vaporwave', 'blocks', 'rainbow', 'nord', 'dracula', 'solarized', 'gruvbox', 'tokyo', 'mocha', 'ocean', 'forest', 'amber', 'monokai'), side_effect='local-setting'),
    CommandSpec('/mode', 'Один агент, Workflow, Pro или авто; модель не меняется', arguments=True, suggestions=('single', 'workflow', 'pro', 'auto'), side_effect='execution-mode'),
    CommandSpec('/pro', 'Pro: auto on|off — явно параллельные задачи [unicore] сам раздаёт исполнителям', arguments=True, suggestions=('status', 'auto on', 'auto off'), busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/route', 'Модель на задачу: auto · fast · strong · off (быстрая и сильная из profile.json)', arguments=True, suggestions=('status', 'auto', 'fast', 'strong', 'off'), busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/complexity', 'Усилие: максимальное — только пресет интерфейса'),
    CommandSpec('/models', 'Выбрать модель (F4): OpenAI, свой сервер, локальная; status — подробно', arguments=True, suggestions=('status',)),
    CommandSpec('/routes', 'Фактические маршруты и результаты исполнителей', arguments=True, busy_allowed=True),
    CommandSpec('/workflow', 'Исполнители Workflow: /workflow claude on|off — Claude Code в терминале (ваша подписка)', aliases=('/office',), arguments=True, session=True, suggestions=('status', 'claude on', 'claude off')),
    CommandSpec('/recover', 'Незавершённые действия; без автоматического повтора', arguments=True, busy_allowed=True),
    CommandSpec('/undo', 'Вернуть файлы, изменённые агентом в последнем ходе', plain=False, side_effect='local-files'),
    CommandSpec('/redo', 'Вернуть правки, отменённые /undo (пока агент не правил дальше)', plain=False, side_effect='local-files'),
    CommandSpec('/commands', 'Свои команды и агенты из Markdown-файлов (.unicore/commands, .claude/commands); new имя — создать', arguments=True, plain=False, suggestions=('new ',), busy_allowed=True),
    CommandSpec('/agent', 'Задача агенту-роли из .unicore/agents/имя.md (или .claude/agents): /agent имя задача; new имя — создать', arguments=True, plain=False, suggestions=('new ',)),
    CommandSpec('/sync', 'Синхронизация с другим устройством по Tailscale: сессии, память, навыки (/sync add <адрес> <код>, /sync, /sync forget N)', aliases=('/синхронизация',), arguments=True, busy_allowed=True, plain=False, side_effect='local-files'),
    CommandSpec('/report', 'Пожаловаться: /report что случилось — жалоба уходит автору на GitHub (логи, версия, система; без ключей) и zip на рабочий стол', aliases=('/жалоба', '/bug'), arguments=True, busy_allowed=True, plain=False, side_effect='local-file'),
    CommandSpec('/format', 'Отформатировать файлы, которые агент менял в этой сессии (ruff, prettier, gofmt, rustfmt); /format путь — один файл', arguments=True, session=True, plain=False, side_effect='local-file'),
    CommandSpec('/rules', 'Правила разрешений: что можно без вопросов, что всегда спрашивать, что запрещено · allow|ask|deny вид: шаблон · remove N', arguments=True, plain=False, suggestions=('allow command: ', 'ask command: ', 'deny path: ', 'deny command: ', 'project deny ', 'remove '), busy_allowed=True, side_effect='permission'),
    CommandSpec('/init', 'Изучить проект и создать или обновить AGENTS.md — его читают все сессии (как в OpenCode)', arguments=True, plain=False),
    CommandSpec('/statistic', 'Сколько токенов ушло: сессия, день, неделя, месяц, по моделям; электричество локальной модели · watts N · price X ₾', arguments=True, plain=False, suggestions=('watts ', 'price ', 'reset'), busy_allowed=True),
    CommandSpec('/backup', 'Бэкапы: снимки проекта перед каждой задачей и восстановление · now · state — копия сессий и памяти', arguments=True, plain=False, suggestions=('now', 'state')),
    CommandSpec('/window', 'Окно контекста модели: показать · /window 512k — задать · /window auto — как у модели', arguments=True, plain=False, busy_allowed=True, suggestions=('128k', '256k', '512k', '1m', 'auto')),
    CommandSpec('/local', 'Свои нейросети плитками: модели этого компьютера и что с ними сделать · find, server — свой llama-server — свой llama-server, [unicore] держит его сам · pull, stop, status', arguments=True, plain=False, suggestions=('find', 'server', 'server max', 'server normal', 'status', 'stop', 'pull ', 'file', '32k')),
    CommandSpec('/doctor', 'Проверить всё: модель, ключ, связь, git, диск, память — и показать отчёт; ничего не меняет', plain=False),
    CommandSpec('/doctor+', 'То же, плюс исправления: применяются только отмеченные вами', plain=False, side_effect='local-files'),
    CommandSpec('/selftest', 'Проверить сам Unicore: все встроенные тесты, около 5 минут, без сети и ключа', plain=False),
    CommandSpec('/selftest+', 'То же плюс живая проверка вашей модели: около 10 запросов во временном проекте', plain=False),
    CommandSpec('/rewind', 'Откат к любому вашему сообщению: код, разговор или оба (Esc Esc)', session=True, plain=False, side_effect='local-files'),
    CommandSpec('/plan', 'Режим ПЛАН: агент только читает и предлагает план; повтор — вернуть прежний режим', session=True, busy_allowed=True, plain=False, side_effect='permission'),
    CommandSpec('/yolo', 'Режим YOLO: правки файлов без вопросов (кроме перезаписи и служебных); Shift+Tab — по кругу', session=True, busy_allowed=True, plain=False, side_effect='permission'),
    CommandSpec('/yolo+', 'Режим YOLO+: правки и команды без вопросов; веб спрашивает', session=True, busy_allowed=True, plain=False, side_effect='permission'),
    CommandSpec('/default', 'Режим ОБЫЧНЫЙ: каждая правка и команда спрашивает', aliases=('/ask',), session=True, busy_allowed=True, plain=False, side_effect='permission'),
    CommandSpec('/autonomy', 'Спрашивать / YOLO / YOLO+ для перечисленных файлов', arguments=True, suggestions=('ask', 'yolo ', 'yolo+ '), session=True, side_effect='permission'),
    CommandSpec('/learn', 'Локальные подтверждаемые уроки', arguments=True, suggestions=('list', 'preview', 'on', 'off'), session=True, side_effect='local-memory'),
    CommandSpec('/memory', 'Память агента: что он запомнил о вас и о проекте; clear user|project; review on|off', arguments=True, suggestions=('clear user', 'clear project', 'review on', 'review off'), side_effect='local-memory'),
    CommandSpec('/me', 'Что агент понял о вас сам: выводы с цитатами и уверенностью; forget (не про меня), off, on, clear', arguments=True, suggestions=('all', 'forget ', 'off', 'on', 'clear'), plain=False, side_effect='local-memory'),
    CommandSpec('/self', 'Самоулучшения агента: правила, бэкапы, откат, замер, правка кода; undo|off|on|backups|rollback|measure|verify|patch', arguments=True, suggestions=('undo', 'off', 'on', 'backups', 'rollback', 'measure on', 'measure off', 'verify', 'patch'), plain=False, side_effect='local-memory'),
    CommandSpec('/bench', 'Бенчмарк: 20 задач во временных копиях, итог таблицей, ток/с и Δ; last · list · stop · задачи через запятую', arguments=True, suggestions=('last', 'list', 'stop'), plain=False, side_effect='model-calls'),
    CommandSpec('/history', 'Поиск по прошлым сессиям этого проекта: /history слова', arguments=True, plain=False),
    CommandSpec('/thoughts', 'Мысли: сводки о работе агента каждые 15 минут; now · every 15m · off · on (F7)', aliases=('/мысли',), arguments=True, suggestions=('now', 'every ', 'off', 'on'), busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/image', 'Прикрепить изображение к сообщению: /image путь.png [текст] (модели со зрением)', arguments=True, session=True, plain=False),
    CommandSpec('/hooks', 'Хуки проекта и пользователя: список, одобрения, последний результат; revoke N|all', arguments=True, suggestions=('revoke ', 'revoke all'), session=True, plain=False, side_effect='permission'),
    CommandSpec('/skills', 'Скиллы: сохранённые процедуры агента; вызов /имя-скилла задача', side_effect='none'),
    CommandSpec('/diagnostics', 'Проверки после правок: какие языковые серверы и проверки работают в проекте', aliases=('/lsp',), busy_allowed=True, plain=False),
    CommandSpec('/mcp', 'MCP-серверы: состояние, инструменты; trust, allow, disable, restart', arguments=True, suggestions=('trust', 'untrust', 'allow ', 'disable ', 'enable ', 'restart ', 'log '), session=True, side_effect='permission'),
    CommandSpec('/preferences', 'Личный стиль: просмотр и явное подтверждение', arguments=True, suggestions=('list', 'on', 'off'), session=True, side_effect='local-memory'),
    CommandSpec('/projects', 'Недавние проекты или явный путь', arguments=True, plain=False),
    CommandSpec('/settings', 'Настройки: лимит ответа, ожидание модели, автосжатие, тема, шрифт, адаптивность тона, анимация', arguments=False, plain=False),
    CommandSpec('/fonts', 'Шрифт и значки: под какой шрифт рисовать интерфейс, курсив', aliases=('/font',), arguments=False, busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/storage', 'Где лежат сессии и память; подтянуть историю из Windows/WSL и старых папок', arguments=False, plain=False),
    CommandSpec('/workspace', 'Границы рабочей копии и разрешённые в ней команды', busy_allowed=True),
    CommandSpec('/import', 'Сессии Claude Code/Codex/OpenCode/Hermes этой папки → новая сессия с контекстом; all · memory · file · ПУТЬ', arguments=True, suggestions=('all', 'memory', 'file', 'clear'), plain=False, side_effect='preview'),
    CommandSpec('/import-office', 'Предпросмотр старого Office в новой пустой сессии', arguments=True, suggestions=('clear',), session=True, side_effect='preview'),
    CommandSpec('/claude', 'Экспериментальный маршрут Claude (выключен) и его ограничения', arguments=True, suggestions=('status', 'login-plan'), plain=False),
    CommandSpec('/btw', 'Разговор в стороне: окно с ответом, можно уточнять дальше и скопировать всё; в историю не попадает', arguments=True, busy_allowed=True, plain=False, side_effect='model-calls'),
    CommandSpec('/check-update', 'Проверить обновления на GitHub сейчас (и так — при каждом запуске)', busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/update', 'Обновить [unicore]: ключ GitHub (один раз), скачать, проверить, перезапуститься', busy_allowed=True, plain=False, side_effect='local-setting'),
    CommandSpec('/git-update', 'Обновления с GitHub: состояние; setup (репозиторий, токен), check, apply, rollback, off, on', arguments=True, suggestions=('setup', 'check', 'apply', 'rollback', 'off', 'on', 'auto '), busy_allowed=True, side_effect='local-setting'),
    CommandSpec('/quit', 'Выйти; текущая работа требует остановки', aliases=('/exit', '/q'), side_effect='exit'),
)
_INDEX = {}
for _spec in COMMANDS:
    for _name in (_spec.name,) + _spec.aliases:
        if _name in _INDEX:
            raise RuntimeError('Duplicate local command')
        _INDEX[_name] = _spec


@dataclass(frozen=True)
class LocalCommand:
    spec: CommandSpec
    arguments: str

    @property
    def text(self):
        return self.spec.name + (' ' + self.arguments if self.arguments else '')


def is_local_command(text):
    return isinstance(text, str) and text.lstrip().startswith('/')


def is_recognized_local_command(text):
    """Machine protocols carry raw tasks, not interactive slash command syntax.

    Only exact registered tokens are reserved there; unknown paths remain data.
    Arguments need not be valid for the reserved-token refusal.
    """
    return is_local_command(text) and text.lstrip().split(maxsplit=1)[0] in _INDEX


def parse_local_command(text):
    if not is_local_command(text):
        return None
    if len(text) > 65536:
        raise LocalCommandError('Команда превышает 65536 символов.')
    parts = text.strip().split(maxsplit=1)
    spec = _INDEX.get(parts[0])
    if spec is None:
        raise LocalCommandError('Неизвестная локальная команда. /help — список команд. Ничего не отправлено модели.')
    arguments = parts[1] if len(parts) == 2 else ''
    if arguments and not spec.arguments:
        raise LocalCommandError(spec.name + ' не принимает аргументы.')
    return LocalCommand(spec, arguments)


def command_help(context=None):
    context = context or CommandContext()
    rows = []
    for spec in COMMANDS:
        if spec.name == '/goal' and not context.goal_available:
            continue
        reason = spec.unavailable(context)
        rows.append(spec.name + (' (' + ', '.join(spec.aliases) + ')' if spec.aliases else '') + ' · ' + spec.description + (' [недоступно: ' + reason + ']' if reason else ''))
    return '\n'.join(rows) + '\nCtrl-P — команды; Ctrl-O — проекты и сессии. @ + Tab — файл/строки проекта или просмотр/удаление RAM-вложения (idle обычная TUI-сессия; managed/Office недоступны). Tab листает подсказки (Shift+Tab — назад); Enter выполняет выбранную команду; Esc закрывает подсказки, сохраняя ввод.\n/clear не удаляет историю или контекст. Путь в задаче начинайте с пояснения: «Посмотри /path». '


def effort_status(model='', arguments=''):
    if arguments not in ('', 'status', 'default'):
        raise LocalCommandError('У текущего Chat Completions adapter нет подтверждённых уровней effort. Доступны /effort status и /effort default; запрос и настройки не изменены.')
    return ('Effort · основной агент' + (' · ' + str(model) if model else '') +
            '\nЗапрошено: default. Фактическое значение: default провайдера, неизвестно.'
            '\nУсилие «макс.» — только пресет интерфейса, не подтверждённый reasoning модели.'
            '\nПереопределение reasoning не отправляется. Эксперты, исполнители и разрешения не меняются.')


# What people reach for most comes first in the «/» menu; the rest keep their order.
FIRST = ('/resume', '/new', '/rewind', '/diff', '/undo', '/backup', '/rules', '/doctor', '/models', '/memory', '/sessions', '/compact',
         '/mode', '/help', '/doctor+', '/status')


def command_completer(context, extra=None):
    """The command menu. `extra` gives [(name, description)] of the person's own commands (custom_commands.py)."""
    from prompt_toolkit.completion import Completer, Completion

    class LocalCompleter(Completer):
        def get_completions(self, document, complete_event):
            if document.cursor_position != len(document.text) or not is_local_command(document.text):
                return
            raw = document.text_before_cursor
            query = raw.lstrip()
            ctx = context()
            if ctx.modal:
                return
            order = {name: rank for rank, name in enumerate(FIRST)}
            for spec in sorted(COMMANDS, key=lambda item: order.get(item.name, len(FIRST))):
                if spec.name == '/goal' and not ctx.goal_available:
                    continue
                candidates = (spec.name,) + spec.aliases
                if any(char.isspace() for char in query):
                    candidates = tuple(spec.name + ' ' + arg for arg in spec.suggestions)
                for candidate in candidates:
                    if candidate.startswith(query) and candidate != query:
                        argument = candidate.partition(' ')[2]

                        def meta(spec=spec, argument=argument):
                            # Read when the menu is drawn, not when it was typed: «/bench» typed while an answer
                            # was finishing stayed «Недоступно» after the task ended (24.11).
                            current = context()
                            reason = spec.unavailable(current, argument)
                            return ('Недоступно: ' + reason) if reason else spec.description
                        item = Completion(candidate, start_position=-len(raw), display=candidate, display_meta=meta)
                        # Enter runs it, or the command itself says why not (never a silent nothing).
                        item.execute_on_enter = not candidate.endswith(' ')
                        item.disabled_reason = spec.unavailable(ctx, argument)
                        yield item
            if extra is not None and not any(char.isspace() for char in query):
                try:
                    own = extra()
                except Exception:  # noqa: BLE001 - a broken commands folder must not break the menu
                    own = ()
                for name, description in own:
                    if name.startswith(query) and name != query:
                        item = Completion(name + ' ', start_position=-len(raw), display=name, display_meta=description)
                        item.execute_on_enter = False
                        item.disabled_reason = None
                        yield item
    return LocalCompleter()
