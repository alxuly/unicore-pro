"""Keys of the input field that terminals send in several ways: Shift+Enter (a new line, like Alt+Enter), and
copying the selected text of the input (Ctrl+A selects all, Ctrl+C copies a selection instead of stopping).

Shift+Enter: most terminals send plain Enter for it; those that tell it apart send a CSI sequence — kitty, WezTerm,
Ghostty, foot, iTerm2 with «CSI u», Windows Terminal: ESC [13;2u; xterm with modifyOtherKeys: ESC [27;2;13~.
Both are mapped to F20 (unused), which the input binds to «new line». No terminal mode is switched on, so every
other key keeps its usual encoding.
"""
SHIFT_ENTER = ('\x1b[13;2u', '\x1b[27;2;13~', '\x1b[13;2~')


def install():
    """Teach prompt_toolkit's input parser the Shift+Enter sequences (idempotent)."""
    try:
        from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
        from prompt_toolkit.keys import Keys
    except Exception:  # noqa: BLE001 - another prompt_toolkit layout: Alt+Enter still works
        return False
    for sequence in SHIFT_ENTER:
        ANSI_SEQUENCES.setdefault(sequence, Keys.F20)
    return True


def copy_selection(buffer, output=None):
    """Copy the input's selection to the clipboard; returns the line for the person."""
    from .clipboard import copy
    document = buffer.document
    start, end = document.selection_range()
    text = document.text[start:end]
    buffer.exit_selection()
    if not text:
        return 'Нечего копировать.'
    where = copy(text, output)
    if where == 'system':
        return 'Скопировано: ' + str(len(text)) + ' симв.'
    from .clipboard import HELP
    if where == 'terminal':
        return 'Отправлено в буфер вашего терминала: ' + str(len(text)) + ' симв. ' + HELP
    return 'Не удалось скопировать: буфера обмена нет, терминал текст не принял. ' + HELP
