""
from __future__ import annotations

from . import runtime_settings as rs
from . import typeface


def items():
    rows = [(key, name, typeface.describe(key)) for key, name, _, _ in typeface.FONTS]
    saved = rs.get('typeface') or 'soul'
    rows += [('style:' + key, 'Курсив · ' + name + (' · сейчас' if key == saved else ''), about)
             for key, name, about in typeface.STYLES]
    return rows


def open_fonts(tui, focus=None):
    from prompt_toolkit.layout import HSplit
    from prompt_toolkit.widgets import Label
    from .described_list import described_list
    from .tui import button, dialog
    rows = items()
    default = focus or rs.get('font') or 'auto'
    tui.picker_kind = 'fonts'
    choices, listing = described_list(rows, default=default)
    values = [value for value, _, _ in rows]
    if default in values:
        choices._selected_index = values.index(default)
    choices.current_value = rs.get('font') or 'auto'          # the radio mark: the saved font
    tui.font_choices = choices

    @choices.control.key_bindings.add('enter')
    def chosen(event):
        apply(tui, choices.values[choices._selected_index][0])

    hint = ('↑/↓ — сразу показывает значки под этот шрифт · Enter — сохранить · Esc — как было.\n'
            'Сам шрифт меняется в настройках терминала; здесь интерфейс подстраивается под него.')
    tui.picker = dialog(title='Шрифт и значки', body=HSplit([listing, Label(hint)]), preferred_width=90,
                        buttons=[button('Сохранить', handler=lambda: apply(tui, choices.values[choices._selected_index][0])),
                                 button('Отмена', handler=lambda: close(tui))], with_background=False)
    tui._picker_floats = tui.picker
    tui._fonts_dialog = tui.picker
    tui.app.layout.focus(choices)
    tui.app.invalidate()


def close(tui):
    typeface.preview(None, None)
    tui._fonts_dialog = None
    tui.close_theme_picker()


def apply(tui, value):
    try:
        if value.startswith('style:'):
            rs.set_value('typeface', value[len('style:'):])
            typeface.preview(None, None)
            tui._fonts_dialog = None
            tui.close_theme_picker()
            open_fonts(tui, focus=value)
            return
        rs.set_value('font', value)
        typeface.forget_choice()
    except (ValueError, OSError) as exc:
        tui.notice('Не сохранено: ' + str(exc))
        return
    close(tui)
    term, _ = typeface.terminal()
    if value == 'auto':
        tui.notice('Значки — под шрифт терминала (' + typeface.summary() + ').')
    elif value == 'safe':
        tui.notice('Значки — только те, что есть в любом шрифте: интерфейс одним шрифтом везде.')
    else:
        tui.notice('Значки — под ' + typeface.NAMES[value] + '. ' + typeface.where(term))


def preview_tick(tui):
    """Called before every frame: the highlighted row is what the screen shows while /fonts is open."""
    dialog = getattr(tui, '_fonts_dialog', None)
    if dialog is None or tui.picker is not dialog:
        if dialog is not None:
            tui._fonts_dialog = None
        typeface.preview(None, None)
        return
    choices = tui.font_choices
    try:
        value = choices.values[choices._selected_index][0]
    except (AttributeError, IndexError):
        return
    if value.startswith('style:'):
        typeface.preview(None, value[len('style:'):])
    else:
        typeface.preview(value, None)


def repaint_if_changed(tui, app):
    """Marks are swapped on the way to the terminal, after the screen diff: a new font needs a full repaint."""
    key = typeface.effective()
    previous = getattr(tui, '_typeface_key', None)
    tui._typeface_key = key
    if previous is not None and previous != key:
        try:
            app.renderer.clear()
        except Exception:  # noqa: BLE001 - a repaint is cosmetic
            pass
