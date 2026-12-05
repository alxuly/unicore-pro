"""The theme picker as tiles (3.12: «выбор из прямоугольных плиток, с равным расстоянием… каждая тема — плитка,
показывающая, что в теме: название темы, и она выглядит как тема, которая на ней написана»).

Every tile is drawn in its own theme: the edge of its top bar (theme_fx.edge — the stars, the metal, the palette
bar…), its name in its text colour on its page, a «[unicore]» chip in its accent and a word in its quiet colour.
Tiles are equal, in rows, with equal gaps; the grid takes as many columns as the window allows.

The widget answers like the RadioList it replaces (values, _selected_index, current_value, control), so the live
preview of the highlighted theme, «Сохранить» and Esc in tui.py work unchanged. Arrows move in two directions,
Enter saves, a click picks a tile and a second click on it saves.
"""
from prompt_toolkit.data_structures import Point
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.mouse_events import MouseEventType

TILE = 26          # cells of a tile
GAP = 2            # cells between tiles (and the frame of the chosen one)
ROWS = 4           # rows of a tile; one empty row between rows of tiles


def _hex(value):
    try:
        r, g, b = (int(part) for part in str(value).split(';'))
    except ValueError:
        return '#808080'
    return '#%02x%02x%02x' % (r, g, b)


def _cells(text):
    from .terminal_ui import cells
    return cells(text)


def _cut(text, width):
    out, used = '', 0
    for char in text:
        size = _cells(char)
        if used + size > width:
            break
        out, used = out + char, used + size
    return out + ' ' * (width - used)


class ThemeTiles:
    def __init__(self, values, default, palettes, on_enter, width=None):
        """values: [(key, label)]; palettes: key -> the theme's palette (for 'auto' — the theme it follows)."""
        self.values = list(values)
        self.palettes = palettes
        self.on_enter = on_enter
        keys = [value for value, _ in self.values]
        self._selected_index = keys.index(default) if default in keys else 0
        self.current_value = self.values[self._selected_index][0]
        self._width = width
        bindings = KeyBindings()

        @bindings.add('left')
        def _left(event):
            self.move(-1)

        @bindings.add('right')
        def _right(event):
            self.move(1)

        @bindings.add('up')
        def _up(event):
            self.move(-self.columns())

        @bindings.add('down')
        def _down(event):
            self.move(self.columns())

        @bindings.add('home')
        def _home(event):
            self.select(0)

        @bindings.add('end')
        def _end(event):
            self.select(len(self.values) - 1)

        self.control = FormattedTextControl(self.fragments, key_bindings=bindings, focusable=True, show_cursor=False,
                                            get_cursor_position=self.cursor)
        self.window = Window(self.control, wrap_lines=False, always_hide_cursor=True,
                             height=lambda: Dimension(min=ROWS + 1, preferred=self.height(), max=self.height()))

    def __pt_container__(self):
        return self.window

    # ------------------------------------------------------------------ layout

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
        rows = -(-len(self.values) // self.columns())
        return rows * (ROWS + 1) - 1

    def cursor(self):
        row = self._selected_index // self.columns()
        return Point(x=0, y=row * (ROWS + 1) + ROWS - 1)

    def move(self, step):
        target = self._selected_index + step
        if 0 <= target < len(self.values):
            self.select(target)

    def select(self, index):
        self._selected_index = max(0, min(len(self.values) - 1, index))
        self.current_value = self.values[self._selected_index][0]

    # ------------------------------------------------------------------ drawing

    def _click(self, index):
        def handler(mouse_event):
            if mouse_event.event_type != MouseEventType.MOUSE_UP:
                return NotImplemented
            if index == self._selected_index:
                self.on_enter()                     # a second click on the chosen tile saves it
            else:
                self.select(index)
            return None
        return handler

    def _tile_row(self, index, row, now):
        """Fragments of one row of one tile, drawn in the tile's own theme."""
        from . import theme_fx
        key, label = self.values[index]
        palette = self.palettes.get(key) or {}
        bg, text, dim, accent = (_hex(palette.get(name, '128;128;128')) for name in ('background', 'text', 'dim', 'accent'))
        click = self._click(index)
        if row in (0, ROWS - 1):
            theme = palette.get('_theme', key)
            glyph = '▄' if row == 0 else '▀'
            edge = theme_fx.edge(theme, palette, glyph, TILE, 0, now=now) if palette else None
            if not edge:
                return [('bg:' + bg + ' ' + accent, (glyph if row == 0 else '▀') * TILE, click)]
            out, used = [], 0
            for style, chars in edge:
                for char in chars:
                    if used < TILE:
                        out.append((style, char, click))
                        used += 1
            return out + [('bg:' + bg, ' ' * (TILE - used), click)]
        if row == 1:
            name = label.split(' · ')[0] if key != 'auto' else 'Как в HOST'
            return [('bg:' + bg + ' ' + text + ' bold', _cut(' ' + name, TILE), click)]
        chip = ' [unicore] '
        rest = _cut(' текст · ' + (label.split(' · ', 1)[1] if ' · ' in label else 'тема'), TILE - 1 - len(chip))
        return [('bg:' + bg, ' ', click), ('bg:' + accent + ' ' + bg + ' bold', chip, click), ('bg:' + bg + ' ' + dim, rest, click)]

    def fragments(self):
        """Rows of tiles. Each tile has one cell on either side for the frame of the chosen one (▐ … ▌), so the gap
        between two tiles is always GAP cells, chosen or not."""
        import time
        now = time.monotonic()
        columns = self.columns()
        out = []
        for start in range(0, len(self.values), columns):
            group = range(start, min(len(self.values), start + columns))
            for row in range(ROWS):
                for index in group:
                    chosen = index == self._selected_index
                    frame = 'class:tiles.chosen' if chosen else 'class:tiles.gap'
                    out.append((frame, '▐' if chosen else ' '))
                    out += self._tile_row(index, row, now)
                    out.append((frame, '▌' if chosen else ' '))
                out.append(('', '\n'))
            if start + columns < len(self.values):
                out.append(('', '\n'))
        if out and out[-1] == ('', '\n'):
            out.pop()
        return out
