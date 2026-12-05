"""Key hints inside the dialogue: a dim «hint:» line, shown when it helps and only once per kind.

The bottom line keeps the mode only; the keys live here instead: the full set at the start, then one
short line when it matters (the first answer taller than the screen, a failed request). Hint lines are
interface notices: never part of a copied answer or of the model's history.
"""
from .terminal_ui import cells
from .transcript_style import HINT

# Spacing of the dialogue (blank lines between blocks): one between any two blocks, none inside a block;
# a hint sits right under the block it explains.
BLOCK_GAP = 1

WELCOME = (       # every variant names Enter, /help, F2, F6, Ctrl-C and Ctrl-Q
    'Enter отправить · Shift+Enter или \\ Enter строка · ↑ прошлые · PgUp/PgDn листать · /resume прошлая сессия · /help команды · F2 тема · F4 модель · F6 чтение · Ctrl-C стоп · Ctrl-Q выход',
    'Enter отправить · Shift+Enter строка · ↑ прошлые · /resume прошлая сессия · /help · F2 тема · F6 чтение · Ctrl-C стоп · Ctrl-Q выход',
    'Enter отправить · Shift+Enter строка · ↑ прошлые · /help · F2 тема · F6 чтение · Ctrl-C стоп · Ctrl-Q выход',
    'Enter отправить · Shift+Enter строка · ↑ прошлые · /help · F2 тема · F6 · Ctrl-C стоп · Ctrl-Q выход',
    'Enter отправить · Shift+Enter строка · /help · F2 тема · F6 · Ctrl-C стоп · Ctrl-Q выход',
    'Enter · Shift+Enter строка · /help · F2 · F6 · Ctrl-C стоп · Ctrl-Q выход',
)   # past the last one the line wraps: two readable rows beat one row of bare key names
LONG_ANSWER = (
    'PgUp/PgDn листать · Ctrl+Home в начало · Esc к новым · ❐ копировать ответ вверху справа',
    'PgUp/PgDn листать · Esc к новым · ❐ копировать ответ вверху',
)
STOPPED = (
    '/recover разобрать остановленный запрос (исход неизвестен) · ↑ вернуть ваш текст',
    '/recover разобрать запрос · ↑ ваш текст',
)
FAILED = (
    '/recover разобрать запрос · /draft ваш неотправленный текст · /status модель и сеть',
    '/recover разобрать запрос · /draft ваш текст',
)


def text_width(tui):
    """Cells a dialogue line has: the terminal minus the side padding, the rail and the scrollbar."""
    columns = tui.app.output.get_size().columns if hasattr(tui, 'app') else 80
    return max(20, columns - 12)   # padding 2+2, rail 2, scrollbar 1, and the wrap margin the transcript keeps


def pick(tui, variants):
    room = text_width(tui) - cells(HINT)
    return next((text for text in variants if cells(text) <= room), variants[-1])


def hint_line(tui, variants):
    return HINT + pick(tui, variants)


def show(tui, kind, variants, *, once=True):
    """Append one hint line under the last block. False when this kind was already shown."""
    shown = tui.__dict__.setdefault('_hints_shown', set())
    if once and kind in shown:
        return False
    shown.add(kind)
    state = tui.state
    if state.transcript and not state.transcript.endswith('\n'):
        state.append('\n')
    state.append(hint_line(tui, variants) + '\n', note=True)
    tui._refresh_transcript()
    return True


def after_answer(tui):
    """The first answer taller than the dialogue: how to read it."""
    from .transcript_style import AGENT
    view = tui._dialogue_view() if hasattr(tui, '_dialogue_view') else None
    if view is None:
        return False
    _, height, rows_of = view
    lines = tui.dialogue.buffer.document.lines
    start = max((number for number, line in enumerate(lines) if line.startswith(AGENT)), default=None)
    if start is None:
        return False
    rows = 0
    for number in range(start, len(lines)):
        rows += rows_of(number)
        if rows > height:
            return show(tui, 'long', LONG_ANSWER)
    return False


SENDABLE = (
    'Enter — отправить снова · /models другая модель · /status модель и сеть',
    'Enter — отправить снова · /models',
)


def after_failure(tui):
    if getattr(tui, 'recovery_pending', False):
        return show(tui, 'failed', FAILED, once=False)
    return show(tui, 'failed', SENDABLE, once=False)
