"""Rectangular tiles for a choice among things (5.12: the launcher of one's own models «плитки прямоугольные»).

Equal tiles in rows with equal gaps, as many columns as the window allows; each has a title, a line under it and a
mark of its kind. Arrows move in two directions, Enter or a click does the tile's thing. The look follows the theme on
screen: the tile is a shade lighter than the page, the chosen one is framed in the accent.
"""
from prompt_toolkit.data_structures import Point
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.mouse_events import MouseEventType

TILE = 28
GAP = 2
ROWS = 4


def _rgb(value):
    try:
        return tuple(int(part) for part in str(value).split(';'))
    except ValueError:
        return (128, 128, 128)


def _hex(rgb):
    return '#%02x%02x%02x' % tuple(max(0, min(255, int(v))) for v in rgb)


def _mix(a, b, share):
    return tuple(x + (y - x) * share for x, y in zip(a, b))


def _cut(text, width):
    from .terminal_ui import cells
    out, used = '', 0
    for char in str(text):
        size = cells(char)
        if used + size > width:
            break
        out, used = out + char, used + size
    return out + ' ' * (width - used)


class Tiles:
    def __init__(self, items, on_enter, palette=None, width=None):
        """items: [(key, title, line, mark)]; on_enter(key) on Enter or a click; palette(): the theme's colours."""
        self.items = list(items)
        self.on_enter = on_enter
        self.palette = palette or (lambda: {})
        self._selected_index = 0
        self._width = width
        keys = KeyBindings()
        keys.add('left')(lambda event: self.move(-1))
        keys.add('right')(lambda event: self.move(1))
        keys.add('up')(lambda event: self.move(-self.columns()))
        keys.add('down')(lambda event: self.move(self.columns()))
        keys.add('enter')(lambda event: self.enter())
        keys.add(' ')(lambda event: self.enter())
        self.control = FormattedTextControl(self.fragments, key_bindings=keys, focusable=True, show_cursor=False,
                                            get_cursor_position=self.cursor)
        self.window = Window(self.control, wrap_lines=False, always_hide_cursor=True,
                             height=lambda: Dimension(min=ROWS, preferred=self.height(), max=self.height()))

    def __pt_container__(self):
        return self.window

    @property
    def current_value(self):
        return self.items[self._selected_index][0] if self.items else None

    def set_items(self, items):
        key = self.current_value
        self.items = list(items)
        keys = [item[0] for item in self.items]
        self._selected_index = keys.index(key) if key in keys else 0

    def width(self):
        info = getattr(self.window, 'render_info', None)
        if info is not None and info.window_width:
            return info.window_width
        if self._width:
            return self._width
        try:
            from prompt_toolkit.application.current import get_app
            return max(TILE + GAP, min(4 * (TILE + GAP), get_app().output.get_size().columns - 12))
        except Exception:  # noqa: BLE001
            return 3 * (TILE + GAP)

    def columns(self):
        return max(1, self.width() // (TILE + GAP))

    def height(self):
        rows = -(-max(1, len(self.items)) // self.columns())
        return rows * (ROWS + 1) - 1

    def cursor(self):
        row = self._selected_index // self.columns()
        return Point(x=0, y=row * (ROWS + 1) + ROWS - 1)

    def move(self, step):
        target = self._selected_index + step
        if 0 <= target < len(self.items):
            self._selected_index = target

    def enter(self):
        if self.items and self.items[self._selected_index][0] is not None:
            self.on_enter(self.items[self._selected_index][0])

    def _click(self, index):
        def handler(event):
            if event.event_type != MouseEventType.MOUSE_UP:
                return NotImplemented
            self._selected_index = index
            self.enter()
            return None
        return handler

    def fragments(self):
        palette = self.palette() or {}
        page, text, dim, accent = (_rgb(palette.get(name, default)) for name, default in
                                   (('background', '20;20;24'), ('text', '230;230;235'), ('dim', '140;140;150'), ('accent', '10;132;255')))
        tile, tile_on = _hex(_mix(page, text, 0.09)), _hex(_mix(page, accent, 0.22))
        out = []
        columns = self.columns()
        for start in range(0, len(self.items), columns):
            group = range(start, min(len(self.items), start + columns))
            for row in range(ROWS):
                for index in group:
                    key, title, line, mark = self.items[index]
                    chosen = index == self._selected_index
                    back = tile_on if chosen else tile
                    click = self._click(index)
                    edge = 'bg:' + _hex(page) + ' ' + (_hex(accent) if chosen else back)
                    out.append(('', ' '))
                    if row == 0:
                        out.append((edge, '▄' * TILE, click))
                    elif row == ROWS - 1:
                        out.append((edge, '▀' * TILE, click))
                    elif row == 1:
                        badge = (' ' + mark + ' ') if mark else ''
                        name = _cut(' ' + title, TILE - len(badge))
                        out.append(('bg:' + back + ' ' + _hex(text) + ' bold', name, click))
                        if badge:
                            out.append(('bg:' + back + ' ' + _hex(accent), badge, click))
                    else:
                        out.append(('bg:' + back + ' ' + _hex(dim), _cut(' ' + line, TILE), click))
                    out.append(('', ' '))
                out.append(('', '\n'))
            out.append(('', '\n'))
        while out and out[-1] == ('', '\n'):
            out.pop()
        return out
