"""A mouse selection in the input keeps going when the pointer leaves it.

3.12 (photo): a drag that went past the input's edge — onto its frame, below it, or past the visible rows of a long
prompt — stopped selecting there: prompt_toolkit hands a mouse event to whatever is under the pointer. While a drag
that started in the input is held, every move and the release go to the input instead, at the nearest of its cells;
past its top or bottom the selection goes on line by line and the text scrolls with it.
"""

from prompt_toolkit.filters import Condition
from prompt_toolkit.keys import Keys
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType


def watch(tui):
    """Wrap the input's mouse handler: a left press there starts a drag, a release ends it."""
    control = tui.editor.control
    original = control.mouse_handler
    tui._input_drag = False

    def handler(event):
        if event.event_type == MouseEventType.MOUSE_DOWN and event.button == MouseButton.LEFT:
            tui._input_drag = True
        elif event.event_type == MouseEventType.MOUSE_UP:
            tui._input_drag = False
        return original(event)

    control.mouse_handler = handler


def parse(data):
    """(x, y, kind, button) of a terminal mouse report, 0-based; None when it cannot be read."""
    from prompt_toolkit.key_binding.bindings.mouse import (typical_mouse_events, urxvt_mouse_events,
                                                           xterm_sgr_mouse_events)
    try:
        if data[2] == 'M':
            code, x, y = map(ord, data[3:6])
            button, kind, _ = typical_mouse_events[code]
            x, y = (x - 0xDC00 if x >= 0xDC00 else x) - 32, (y - 0xDC00 if y >= 0xDC00 else y) - 32
        else:
            body = data[2:]
            sgr = body[:1] == '<'
            body = body[1:] if sgr else body
            code, x, y = map(int, body[:-1].split(';'))
            if sgr:
                button, kind, _ = xterm_sgr_mouse_events[code, body[-1]]
            else:
                button, kind, _ = urxvt_mouse_events.get(code, (MouseButton.UNKNOWN, MouseEventType.MOUSE_MOVE, None))
    except (KeyError, ValueError, IndexError, TypeError):
        return None
    return x - 1, y - 1, kind, button


def install(tui, keys):
    dragging = Condition(lambda: bool(getattr(tui, '_input_drag', False)))

    @keys.add(Keys.Vt100MouseEvent, filter=dragging, eager=True)
    def follow(event):
        parsed = parse(event.data)
        info = getattr(tui.editor.window, 'render_info', None)
        if parsed is None or info is None:
            tui._input_drag = False
            return NotImplemented
        x, y, kind, button = parsed
        if kind not in (MouseEventType.MOUSE_MOVE, MouseEventType.MOUSE_UP):
            tui._input_drag = False                  # a new press or the wheel: the drag is over
            return NotImplemented
        try:
            y -= event.app.renderer.rows_above_layout
        except Exception:  # noqa: BLE001
            pass
        left, top = info._x_offset, info._y_offset
        width, height = max(1, info.window_width), max(1, info.window_height)
        cx, cy = min(max(x, left), left + width - 1), min(max(y, top), top + height - 1)
        outside = y != cy
        if kind == MouseEventType.MOUSE_UP and outside:
            tui._input_drag = False                  # released past the top or bottom: the selection stays as it is
            event.app.invalidate()
            return None
        try:
            handler = event.app.renderer.mouse_handlers.mouse_handlers[cy][cx]
        except (IndexError, KeyError):
            return NotImplemented
        result = handler(MouseEvent(position=_point(cx, cy), event_type=kind,
                                    button=button if kind == MouseEventType.MOUSE_MOVE else MouseButton.LEFT,
                                    modifiers=frozenset()))
        buffer = tui.editor.buffer
        if kind == MouseEventType.MOUSE_MOVE and buffer.selection_state is not None:
            document = buffer.document
            if y > top + height - 1:                 # past the bottom: one more line (the input scrolls), then the end
                if document.cursor_position_row < document.line_count - 1:
                    buffer.cursor_down()
                else:
                    buffer.cursor_position = len(buffer.text)
            elif y < top:                            # past the top: one line up, then the start
                if document.cursor_position_row > 0:
                    buffer.cursor_up()
                else:
                    buffer.cursor_position = 0
        if kind == MouseEventType.MOUSE_UP:
            tui._input_drag = False
        event.app.invalidate()
        return result


def _point(x, y):
    from prompt_toolkit.data_structures import Point
    return Point(x=x, y=y)
