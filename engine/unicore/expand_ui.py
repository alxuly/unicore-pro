"""«Развернуть» in the top bar: one switch for everything the dialogue keeps folded.

The dialogue folds three things to stay short: the model's thoughts (a «Думал N с» button), a run of small steps
(«✓ Изучение · … ▸ развернуть») and long change panels («▸ ещё N строк»). Each opens with its own click. The switch
opens all of them at once and keeps new ones open as they arrive; pressed again, it folds everything back. It only
changes what is drawn: nothing is sent to the model and the saved session is the same either way.
"""
from .terminal_ui import cells


def is_on(tui):
    return bool(tui.__dict__.get('_expanded'))


def chip(tui):
    """Fragments of the button in the top bar (after «Мысли»)."""
    handler = lambda event: _mouse(tui, event)      # noqa: E731
    if is_on(tui):
        return [('class:topbar', ' ', handler), ('class:topbar.warn', ' ▴ Свернуть ', handler)]
    return [('class:topbar', ' ', handler), ('class:topbar.live', '▾', handler), ('class:topbar.dim', ' Развернуть ', handler)]


def chip_width(tui):
    return sum(cells(fragment[1]) for fragment in chip(tui))


def _mouse(tui, mouse_event):
    from prompt_toolkit.mouse_events import MouseEventType
    if mouse_event.event_type == MouseEventType.MOUSE_UP:
        toggle(tui)
        return None
    return NotImplemented


def toggle(tui, on=None):
    """Open (or fold) every thought block, step group and change panel of the dialogue. Returns how many changed."""
    off_loop = getattr(tui, 'off_loop', None)
    if callable(off_loop) and off_loop():
        tui._dispatch(lambda: toggle(tui, on))
        return 0
    on = (not is_on(tui)) if on is None else bool(on)
    tui._expanded = on
    changed = 0
    state = tui.state
    try:
        thoughts = tui._live_thoughts()
        thoughts.open = on                                  # the blocks to come follow it
        for block in reversed(thoughts.blocks):             # newest first: equal buttons are told apart by position
            if block['open'] != on:
                block['open'] = on
                if thoughts._redraw(block):
                    changed += 1
                else:
                    block['open'] = not on
    except Exception:  # noqa: BLE001 - display only
        pass
    try:
        from .live_steps import summary
        for run in reversed(tui.__dict__.get('_step_groups', [])):
            if run['open'] == on:
                continue
            new = ''.join(item + '\n' for item in run['lines']) if on else summary(run['lines']) + '\n'
            if run['shown'] and state.replace_last(run['shown'], new, ui=True):
                run['open'], run['shown'] = on, new
                changed += 1
    except Exception:  # noqa: BLE001
        pass
    try:
        for panel in reversed(tui.__dict__.get('_diff_panels', [])):
            old, new = (panel['short'], panel['full']) if on else (panel['full'], panel['short'])
            if state.replace_last(old, new, ui=True):
                changed += 1
    except Exception:  # noqa: BLE001
        pass
    tui._refresh_transcript()
    tui._toast(('Развёрнуто: мысли, шаги и правки целиком' if on else 'Свёрнуто: мысли, шаги и длинные правки под кнопками')
               + (' · изменено блоков: %d' % changed if changed else ''), 3)
    if hasattr(tui, 'app'):
        tui.app.invalidate()
    return changed
