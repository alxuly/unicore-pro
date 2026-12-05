"""/help in the full-screen dialogue: commands in groups, names in one column, keys at the end.

The plain terminal keeps commands.command_help(); this is the same list (same descriptions and
availability), only arranged for reading. A command that is in no group lands in «Ещё».
"""
from .terminal_ui import cells

GROUPS = (
    ('Задача и ход работы', ('/btw', '/stop', '/undo', '/rewind', '/doctor', '/doctor+', '/selftest', '/selftest+', '/plan', '/goal', '/recover', '/draft', '/drafts', '/diff', '/editor')),
    ('Режимы и разрешения', ('/default', '/yolo', '/yolo+', '/autonomy', '/mode', '/pro', '/route', '/workflow', '/routes', '/complexity', '/effort')),
    ('Контекст и сессии', ('/context', '/compact', '/autocompact', '/resume', '/sessions', '/new', '/rename', '/history', '/import',
                           '/import-office', '/export', '/clear', '/projects', '/workspace')),
    ('Память и обучение', ('/memory', '/me', '/self', '/skills', '/learn', '/preferences', '/thoughts', '/bench')),
    ('Модель, вид, подключения', ('/models', '/theme', '/fonts', '/status', '/mcp', '/diagnostics', '/claude')),
    ('Обновления', ('/check-update', '/update', '/git-update')),
    ('Выход', ('/help', '/quit')),
)
KEYS = (
    ('Enter', 'отправить · Alt+Enter — новая строка · ↑/↓ — ваши прошлые сообщения'),
    ('PgUp/PgDn', 'листать диалог (Mac: Fn+↑/↓, в Терминале Shift+Fn+↑/↓) · колесо, тачпад, Shift+↑/↓'),
    ('Esc', 'к новым сообщениям · Ctrl+Home / Ctrl+End — начало и конец'),
    ('Ctrl-C', 'остановить задачу · Ctrl-Q — выйти'),
    ('Shift+Tab', 'режим разрешений (или щелчок по плашке внизу)'),
    ('F2', 'тема · F4 или щелчок по модели — модели · F6 — режим чтения · F7 или «◇ Мысли» — сводки'),
    ('Ctrl-P', 'команды · Ctrl-O — проекты и сессии · @ + Tab — файл или строки проекта'),
    ('Мышь', 'выделение копирует · правая кнопка — выделенное или сообщение · «❐ копировать ответ» вверху'),
    ('Выделение', 'терминала: с зажатой Fn (Терминал), Option (iTerm2) или Shift'),
)


def render(context):
    from .commands import COMMANDS
    specs = {}
    for spec in COMMANDS:
        if spec.name == '/goal' and not getattr(context, 'goal_available', False):
            continue
        specs[spec.name] = spec
    placed = {name for _, names in GROUPS for name in names}
    groups = [(title, [specs[name] for name in names if name in specs]) for title, names in GROUPS]
    rest = [spec for name, spec in specs.items() if name not in placed]
    if rest:
        groups.insert(-1, ('Ещё', rest))

    def label(spec):
        return spec.name + (' ' + ' '.join(spec.aliases) if spec.aliases else '')
    width = min(24, max(cells(label(spec)) for _, items in groups for spec in items))
    lines = ['Команды · Tab листает подсказки, Enter выполняет; описание — справа']
    for title, items in groups:
        if not items:
            continue
        lines += ['', title]
        for spec in items:
            reason = spec.unavailable(context)
            name = label(spec)
            lines.append('  ' + name + ' ' * max(1, width - cells(name) + 2) + spec.description
                         + (' [недоступно: ' + reason + ']' if reason else ''))
    key_width = max(cells(key) for key, _ in KEYS)
    lines += ['', 'Клавиши']
    lines += ['  ' + key + ' ' * (key_width - cells(key) + 2) + text for key, text in KEYS]
    lines += ['', '/clear очищает только экран. Путь в задаче начинайте с пояснения: «Посмотри /path».']
    return '\n'.join(lines)
