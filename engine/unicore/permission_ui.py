"""The footer mode pill, its menu, Shift+Tab cycling and /yolo /yolo+ /default /ask /plan (permission_modes.py).

Every switch here comes from the person's keypress, click or typed command. Going above what the launch allowed
opens one confirmation dialog first; going down never asks.
"""
from .permission_modes import EXPLAIN, ICON, LABEL, MODES, SHORT, STYLE

COMMANDS = {'/yolo': 'yolo', '/yolo+': 'yolo_plus', '/default': 'default', '/ask': 'default', '/plan': 'plan'}
HINT = ' ⇧Tab или клик — сменить режим'


def ladder(ui):
    return getattr(getattr(ui, 'terminal', None), 'permissions', None)


def badge(ui):
    """(label, explanation for the status line, style) when the ladder is active, else None."""
    current = ladder(ui)
    if current is None:
        return None
    if current.mode == 'default':
        view = getattr(getattr(ui, 'agent', None), 'autonomy_view', None)
        try:
            if callable(view) and view().get('mode') in ('yolo', 'yolo_plus'):
                return None                    # an exact-file /autonomy grant is shown the way it always was
        except Exception:  # noqa: BLE001
            pass
    core = getattr(getattr(ui, 'modes', None), 'executor', None)
    return LABEL[current.mode], current.explanation(getattr(core, 'allow_web', False) is True), STYLE[current.mode]


def pill(ui, badge_text, style):
    """Footer fragments: a rounded pill with an icon; a click opens the mode menu."""
    def click(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type == MouseEventType.MOUSE_UP:
            open_menu(ui)
        return None
    icon = next((ICON[mode] for mode in MODES if LABEL[mode] == badge_text), '')
    text = ' ' + (icon + ' ' if icon else '') + badge_text + ' '
    if ladder(ui) is None:
        return [(style, text)]
    edge = style + '.edge'
    return [(edge, '▐', click), (style, text, click), (edge, '▌', click)]


def _apply(ui, target):
    current = ladder(ui)
    try:
        notice = current.select(target)
    except (ValueError, RuntimeError) as exc:
        ui.notice(str(exc))
        return False
    ui.notice(notice)
    ui.app.invalidate()
    return True


def select(ui, target):
    """Switch on the person's request; confirmation first when going above the launch flags."""
    current = ladder(ui)
    if current is None:
        if target == 'plan':
            from .plan_mode import toggle
            try:
                ui.notice(toggle(None if getattr(ui, 'claude_selected', False) else ui.agent))
            except (ValueError, RuntimeError) as exc:
                ui.notice(str(exc))
                return False
            ui.app.invalidate()
            return True
        ui.notice('Режимы YOLO/YOLO+ переключаются в обычной полноэкранной сессии. Здесь — /autonomy для точных '
                  'файлов. Права не изменены.')
        return False
    if target == 'plan' and current.mode == 'plan':
        target = current.before_plan                       # /plan again: exactly the mode it left
    if current.needs_confirmation(target):
        confirm(ui, target)
        return True
    return _apply(ui, target)


def command(ui, name):
    return select(ui, COMMANDS[name])


def cycle(ui):
    current = ladder(ui)
    if current is None:
        ui.notice('Режимы переключаются в обычной полноэкранной сессии. Права не изменены.')
        return False
    return select(ui, current.next_mode())


def _blocked(ui):
    return ui.pending is not None or ui.picker is not None or ui.state.closing


def open_menu(ui):
    from prompt_toolkit.layout import HSplit
    from prompt_toolkit.widgets import Label, RadioList
    from .tui import button, dialog
    current = ladder(ui)
    if current is None or _blocked(ui):
        if current is None:
            ui.notice('Режим запуска: ' + (badge(ui) or ('', '', ''))[0] + '. Переключение режимов доступно в обычной '
                      'полноэкранной сессии; /autonomy — точные файлы.')
        return False
    from .described_list import described_list
    from .permission_modes import DESCRIBE, ICON
    choices, listing = described_list(
        [(mode, ICON[mode] + ' ' + LABEL[mode] + ('  · подтверждение' if current.needs_confirmation(mode) else ''),
          DESCRIBE[mode]) for mode in MODES], default=current.mode, dialog_width=100)
    ui.mode_choices = choices

    def apply_choice():
        value = choices.values[choices._selected_index][0]
        ui.close_theme_picker()
        select(ui, value)

    @choices.control.key_bindings.add('enter')
    def apply_highlighted(event):
        apply_choice()
    hint = Label('↑/↓ выбрать · Enter применить · Esc оставить · меняете только вы')
    ui.picker = dialog(title='Режим разрешений', body=HSplit([listing, hint]), preferred_width=100,
                       buttons=[button('Применить', handler=apply_choice), button('Отмена', handler=ui.close_theme_picker)],
                       with_background=False)
    ui._picker_floats = ui.picker
    ui.app.layout.focus(choices)
    ui.app.invalidate()
    return True


def confirm(ui, target):
    from prompt_toolkit.widgets import Label
    from .tui import button, dialog
    if _blocked(ui):
        ui.notice('Сначала закройте диалог; режим не изменён.')
        return False
    def enable():
        ui.close_theme_picker()
        _apply(ui, target)

    body = Label(EXPLAIN[target] + '.\n\nЗапуск разрешал меньше. Включить ' + LABEL[target] + '? Это решение действует до '
                 'выхода из [unicore] или смены режима; модель его не меняет.\nY — включить · N или Esc — отмена.')
    cancel = button('Отмена', handler=ui.close_theme_picker)
    accept = button('Включить', handler=enable)
    # The dialog is modal, so Y/N live on its buttons (where the focus is), not on an outer container.
    for widget in (accept, cancel):
        for key in ('y', 'Y', 'н', 'Н'):
            widget.control.key_bindings.add(key)(lambda event: enable())
        for key in ('n', 'N', 'т', 'Т'):
            widget.control.key_bindings.add(key)(lambda event: ui.close_theme_picker())
        # A space must not raise the rights: someone who keeps typing without seeing the dialog pressed «Включить»
        # with the first space (found in the 25.11 visual check). Enter, Y and N still answer.
        widget.control.key_bindings.add(' ')(lambda event: None)
    ui.picker = dialog(title='Повысить режим до ' + LABEL[target] + '?', body=body, preferred_width=80,
                       buttons=[accept, cancel], with_background=False)
    ui._picker_floats = ui.picker
    ui.mode_confirm_target = target
    # The person typed /yolo or /yolo+ themself: Enter confirms (the model cannot type commands); Esc/N cancel.
    ui.app.layout.focus(accept)
    ui.app.invalidate()
    return True
