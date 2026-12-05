"""Decorations of the top bar edges per theme, the animation of the «Радуга» and «Космос» themes, and the
shimmer of the «[unicore]» name (the top bar tab and the label of every answer) in all themes.

The shimmer does not redraw the interface: a full frame of a long dialogue costs ~0.1 s of Python, and eight of
them a second kept a whole processor core busy on an idle screen (measured, 27.11). Instead the few letters are
painted straight over the last drawn frame (Animator.paint): the cursor is saved, the letters are written in their
new colours where the frame shows them, the cursor is restored. An idle second of it costs about a millisecond.

The half-row edges above and below the top bar (view_ui.topbar_edge) are drawn here per theme: a moving rainbow
(rainbow), a slowly twinkling starfield (cosmos), a sunset gradient pink → cyan (vaporwave), grass over dirt in
pixel blocks (blocks), brushed metal with a glint passing every few seconds (steel, gold, copper, chrome — R4.3.57).
Other themes keep the plain edge. Animated themes repaint a few times a second through one
daemon thread; the rest of the screen is not touched and nothing is drawn when the terminal is too small.
"""
import colorsys
import math
import os
import threading
import time

ANIMATED = {'rainbow': 0.12, 'cosmos': 0.7, 'steel': 0.12, 'gold': 0.12, 'copper': 0.12, 'chrome': 0.12,
            'matrix': 0.35, 'ocean': 0.45}
FRAME = 0.12                                    # seconds between frames of the name's shimmer (every theme)


def enabled():
    """Motion is on unless UNICORE_THEME_FX=0 (a slow link, or a taste for a still screen)."""
    if os.environ.get('UNICORE_THEME_FX') in ('0', '1'):
        return os.environ['UNICORE_THEME_FX'] == '1'
    from .platform_compat import ish
    return not ish()


def frame(now=None):
    return int((time.monotonic() if now is None else now) / FRAME)
METAL = ('steel', 'gold', 'copper', 'chrome')
# 3.12 («половина тем не закончена — хедер и т.д.»): every theme has its own edges now, each in its own spirit.
# Strict themes get a thin line (▂ ▔: half the plain half-block), the colourful ones their palette.
PALETTE_BARS = {                                # the theme's famous colours, in equal segments
    'solarized': ('#b58900', '#cb4b16', '#dc322f', '#d33682', '#6c71c4', '#268bd2', '#2aa198', '#859900'),
    'monokai': ('#f92672', '#fd971f', '#e6db74', '#a6e22e', '#66d9ef', '#ae81ff'),
    'gruvbox': ('#fb4934', '#fe8019', '#fabd2f', '#b8bb26', '#8ec07c', '#83a598', '#d3869b'),
}
GRADIENTS = {                                   # a smooth run through these colours
    'unicore': ('#ff6fb5', '#b07cff', '#ff6fb5'),
    'nord': ('#a3be8c', '#8fbcbb', '#88c0d0', '#81a1c1', '#b48ead'),
    'dracula': ('#bd93f9', '#ff79c6', '#8be9fd', '#bd93f9'),
    'tokyo': ('#7aa2f7', '#bb9af7', '#f7768e', '#7dcfff'),
    'mocha': ('#f5e0dc', '#f5c2e7', '#cba6f7', '#f38ba8', '#fab387', '#f9e2af', '#a6e3a1', '#94e2d5', '#89b4fa', '#b4befe'),
    'burgundy': ('#5a0f1e', '#da5c7c', '#f3c0cc', '#da5c7c', '#5a0f1e'),
}
THIN = {                                        # one quiet line, the accent fading to the page at both ends
    'grey': None, 'graphite': None, 'onyx': None, 'redwhite': None, 'burgundy-cream': '#b08d3c',
}
DECORATED = ('rainbow', 'vaporwave', 'blocks', 'cosmos', 'host', 'matrix', 'ocean', 'forest', 'amber') + METAL \
    + tuple(PALETTE_BARS) + tuple(GRADIENTS) + tuple(THIN)


def _hex(r, g, b):
    return '#%02x%02x%02x' % (max(0, min(255, int(r))), max(0, min(255, int(g))), max(0, min(255, int(b))))


def _rgb(value):
    return tuple(int(v) for v in value.split(';'))


def _hue(position):
    r, g, b = colorsys.hsv_to_rgb(position % 1.0, 0.78, 1.0)
    return _hex(r * 255, g * 255, b * 255)


def edge(theme, palette, glyph, width, brand, now=None):
    """Fragments for one edge row, or None for the plain edge."""
    now = time.monotonic() if now is None else now
    bg = _hex(*_rgb(palette['background']))
    upper = glyph == '▄'
    if theme == 'rainbow':
        shift = now * 0.35 + (0.0 if upper else 0.08)
        thin = '▂' if upper else '▔'          # half as thick as the plain half-block edge
        return [('bg:' + bg + ' ' + _hue(shift - index / 42.0), thin) for index in range(width)]
    if theme == 'vaporwave':
        pink, cyan = (255, 113, 206), (1, 205, 254)
        out = []
        for index in range(width):
            share = index / max(1, width - 1)
            share = share if upper else 1 - share
            color = _hex(*(p + (c - p) * share for p, c in zip(pink, cyan)))
            out.append(('bg:' + bg + ' ' + color, glyph))
        return out
    if theme == 'blocks':
        grass, grass2, dirt, dirt2 = '#6abe30', '#4f9a22', '#7a5230', '#5e3d22'
        if upper:
            return [('bg:' + bg + ' ' + (grass if (index // 2) % 3 else grass2), glyph) for index in range(width)]
        return [('bg:' + bg + ' ' + (dirt if (index // 2) % 2 else dirt2), glyph) for index in range(width)]
    if theme in METAL:
        return metal(palette, glyph, width, upper, now)
    if theme in PALETTE_BARS:
        colors = PALETTE_BARS[theme]
        thin = '▂' if upper else '▔'
        return [('bg:' + bg + ' ' + colors[min(len(colors) - 1, index * len(colors) // max(1, width))], thin)
                for index in range(width)]
    if theme in GRADIENTS:
        stops = [tuple(int(color[i:i + 2], 16) for i in (1, 3, 5)) for color in GRADIENTS[theme]]
        thin = '▂' if upper else '▔'
        out = []
        for index in range(width):
            share = index / max(1, width - 1)
            share = share if upper else 1 - share
            place = share * (len(stops) - 1)
            low = min(len(stops) - 2, int(place))
            part = place - low
            out.append(('bg:' + bg + ' ' + _hex(*(a + (b - a) * part for a, b in zip(stops[low], stops[low + 1]))), thin))
        return out
    if theme in THIN:
        accent, page = _rgb(palette['accent']), _rgb(palette['background'])
        thread = THIN[theme]
        thin = '▂' if upper else '▔'
        out = []
        for index in range(width):
            edge_share = min(index, width - 1 - index) / max(1, width * 0.18)      # fade in over the outer 18 %
            strength = max(0.0, min(1.0, edge_share)) * (0.85 if upper else 0.5)
            color = _hex(*(p + (a - p) * strength for a, p in zip(accent, page)))
            if thread and not upper and index % 6 == 3 and 0.2 < strength:
                color = thread                                                   # a gold thread under the bar
            out.append(('bg:' + bg + ' ' + color, thin))
        return out
    if theme == 'host':                       # embers: the red smoulders unevenly, a few sparks brighter
        out = []
        for index in range(width):
            seed = (index * 2654435761 + (0 if upper else 97)) % 101
            color = '#ff4a3d' if seed < 7 else '#c8102e' if seed < 62 else '#7a0a1c'
            out.append(('bg:' + bg + ' ' + color, glyph if upper else '▔'))
        return out
    if theme == 'matrix':                        # digital rain along the top: glyphs flicker green
        tick = int(now / ANIMATED['matrix'])
        out = []
        for index in range(width):
            seed = (index * 7919 + tick * (index % 7 + 1)) % 53
            if not upper:
                out.append(('bg:' + bg + ' #1f6b3a', '▔'))
            elif seed < 9:
                out.append(('bg:' + bg + ' ' + ('#b6ffcc' if seed < 2 else '#39ff78' if seed < 5 else '#1f9e4a'),
                            '01ｱｲｳｴｵｶｷｸｹｺｻｼｽｾ'[(index + tick) % 16]))
            else:
                out.append(('bg:' + bg, ' '))
        return out
    if theme == 'ocean':                         # a slow swell: the wave's height and colour move along
        out = []
        heights = ' ▂▂▄▄'                        # only marks every font has (typeface.py)
        for index in range(width):
            wave = math.sin(index * 0.22 - now * 1.4) * 0.5 + 0.5
            if upper:
                char = heights[int(wave * 4.99)]
                color = _hex(*(a + (b - a) * wave for a, b in zip((14, 60, 110), (64, 196, 255))))
            else:
                char, color = '▔', _hex(*(a + (b - a) * wave * 0.6 for a, b in zip((10, 40, 70), (40, 120, 170))))
            out.append(('bg:' + bg + ' ' + color, char))
        return out
    if theme == 'forest':                        # a line of treetops over moss
        out = []
        tops = '▄▂▄█▄▂▄█▂▄'
        for index in range(width):
            seed = (index * 31 + index // 3 * 7) % 10
            if upper:
                out.append(('bg:' + bg + ' ' + ('#5f8f3e' if seed % 3 else '#8fc968'), tops[seed]))
            else:
                out.append(('bg:' + bg + ' ' + ('#2f4a26' if index % 4 else '#3d5f30'), '▔'))
        return out
    if theme == 'amber':                         # a CRT scanline: amber bands of the phosphor
        out = []
        for index in range(width):
            band = (index // 2) % 3
            color = ('#ffb000', '#cc8a00', '#995f00')[band] if upper else '#5a3a00'
            out.append(('bg:' + bg + ' ' + color, '▂' if upper else '▔'))
        return out
    if theme == 'cosmos':
        accent = _hex(*_rgb(palette['accent']))
        dim = _hex(*_rgb(palette['dim']))
        frame = int(now / ANIMATED['cosmos'])
        out = [('bg:' + bg + ' ' + accent, glyph * min(width, brand))]
        for index in range(brand, width):
            seed = (index * 7919 + (0 if upper else 104729)) % 97
            if seed in (3, 41, 77):                    # a star: twinkles between bright and dim
                bright = (frame + index) % 4 != 0
                out.append(('bg:' + bg + ' ' + ('#ffffff' if bright else dim), '✦' if bright else '·'))
            elif seed in (17, 59):
                out.append(('bg:' + bg + ' ' + dim, '·'))
            else:
                out.append(('bg:' + bg, ' '))
        return out
    return None


def metal(palette, glyph, width, upper, now):
    """Brushed metal: the accent between its shadow and its highlight in fine uneven bands, and a soft glint that
    runs along the edge every few seconds (the lower edge a little later, like light on a bevel)."""
    accent, page = _rgb(palette['accent']), _rgb(palette['background'])
    white = (255, 255, 255)
    shadow = tuple(a + (p - a) * 0.45 for a, p in zip(accent, page))
    highlight = tuple(a + (w - a) * 0.45 for a, w in zip(accent, white))
    bg = _hex(*page)
    period = 5.0
    phase = ((now + (0.0 if upper else 0.25)) % period) / period          # 0..1 over a few seconds
    center = (phase * 1.6 - 0.3) * width                                   # off-screen at both ends
    out = []
    for index in range(width):
        grain = 0.5 + 0.32 * math.sin(index * 0.83 + (0.0 if upper else 1.9)) + 0.18 * math.sin(index * 2.71)
        grain = max(0.0, min(1.0, grain))
        color = tuple(s + (h - s) * grain for s, h in zip(shadow, highlight))
        glint = max(0.0, 1.0 - abs(index - center) / 5.0)
        if glint:
            color = tuple(c + (w - c) * glint * 0.85 for c, w in zip(color, white))
        out.append(('bg:' + bg + ' ' + _hex(*color), glyph))
    return out


NAME = '[unicore]'


def shimmer(count, theme, palette, now=None):
    """(r, g, b) for each of `count` letters of a name with light running through it: from the theme's dim colour
    through its accent to the text colour and back, a wave that moves left to right (the rainbow theme: its hues).
    Works on dark and light themes alike, because every colour comes from the theme itself. None: no palette."""
    now = time.monotonic() if now is None else now
    if theme == 'rainbow':
        return [tuple(int(part * 255) for part in colorsys.hsv_to_rgb((now * 0.35 + index / 10.0) % 1.0, 0.78, 1.0))
                for index in range(count)]
    try:
        dim, accent, bright = _rgb(palette['dim']), _rgb(palette['accent']), _rgb(palette['text'])
    except (KeyError, TypeError, ValueError):
        return None
    out = []
    for index in range(count):
        wave = (0.5 + 0.5 * math.sin(now * 2.4 - index * 0.5)) ** 2      # mostly calm, a short bright crest
        if wave < 0.5:
            low, high, share = dim, accent, wave * 2
        else:
            low, high, share = accent, bright, (wave - 0.5) * 2
        out.append(tuple(int(a + (b - a) * share) for a, b in zip(low, high)))
    return out


def find_names(screen, columns):
    """[(row, column, style)] of every «[unicore]» the drawn frame shows as a name: the label of an answer
    («[unicore] ›») and the tab of the top bar. A menu or a window over the dialogue hides the letters, so nothing
    is found under it; text that merely mentions the name is left alone."""
    found, letters, size = [], list(NAME), len(NAME)
    for y, row in list(screen.data_buffer.items()):
        if not row:
            continue
        cells = [row[x].char if x in row else ' ' for x in range(columns)]
        start = 0
        while True:
            try:
                at = cells.index('[', start)
            except ValueError:
                break
            start = at + 1
            if cells[at:at + size] != letters:
                continue
            style = row[at].style
            if 'select' in style:
                continue                                    # your selection keeps its own colours
            if cells[at + size:at + size + 2] == [' ', '›'] or 'topbar.brand' in style:
                found.append((y, at, style))
    return found


def brand(theme, text, now=None):
    """The «[unicore]» tab in rainbow letters for the rainbow theme; None keeps the theme's own tab."""
    if theme != 'rainbow':
        return None
    now = time.monotonic() if now is None else now
    return [('bg:#1a1030 ' + _hue(now * 0.35 + index / 10.0), char) for index, char in enumerate(text)]


class Animator:
    """Repaints the screen a few times a second while an animated theme is shown."""

    def __init__(self, tui):
        self.tui = tui
        self.stop = threading.Event()
        self.thread = None

    _running = None      # one per process: a new interface (after the model is chosen) retires the old one's

    def start(self):
        # On again (R4.3.28). It was switched off in R4.3.23 on suspicion of the render crashes; those were a faulty
        # processor (a plain Python loop segfaulted without Unicore), not this thread. UNICORE_THEME_FX=0 stops it.
        if not enabled():
            return
        previous = Animator._running
        if previous is not None and previous is not self:
            previous.stop.set()
        Animator._running = self
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name='unicore-theme-fx', daemon=True)
            self.thread.start()

    def _run(self):
        redrawn = 0.0
        while not self.stop.is_set():
            ui = getattr(self.tui, 'ui', None)
            theme = getattr(ui, 'shown_theme', None)
            if theme is None:
                self.stop.wait(0.5)
                continue
            app = getattr(self.tui, 'app', None)
            try:
                if app is not None and getattr(app, 'is_running', False):
                    interval = ANIMATED.get(theme)            # these themes redraw their edges (a full frame)
                    if interval is not None and time.monotonic() - redrawn >= interval:
                        redrawn = time.monotonic()
                        app.invalidate()
                    loop = getattr(self.tui, 'loop', None)    # the name's shimmer: painted on the interface thread
                    if loop is not None and not loop.is_closed():
                        loop.call_soon_threadsafe(self.paint)
            except Exception:  # noqa: BLE001 - a decoration never breaks the session
                pass
            self.stop.wait(FRAME)

    def paint(self):
        """Write the letters of every visible «[unicore]» in this moment's colours, over the frame as drawn."""
        try:
            tui = self.tui
            app = getattr(tui, 'app', None)
            if (app is None or not app.is_running or app.is_done or self.stop.is_set()
                    or getattr(tui, 'external_editor_running', False)):
                return
            output = app.output
            if type(output).__name__ not in ('Vt100_Output', 'Windows10_Output', 'ConEmuOutput'):
                return                                       # the old Windows console does not read escape codes
            renderer = app.renderer
            screen = renderer.last_rendered_screen
            styles = getattr(renderer, '_attrs_for_style', None)
            if screen is None or styles is None or getattr(renderer, 'waiting_for_cpr', False):
                return
            ui = getattr(tui, 'ui', None)
            theme = getattr(ui, 'shown_theme', '')
            if getattr(self, '_frame_of', None) is not screen:      # a new frame was drawn: look for the names again
                self._names = find_names(screen, output.get_size().columns)
                self._frame_of = screen
            if not self._names:
                return
            colours = shimmer(len(NAME), theme, getattr(ui, 'palette', None))
            if colours is None:
                return
            depth = str(getattr(app, 'color_depth', '')).upper()
            if 'DEPTH_24' in depth:
                ink = ['38;2;%d;%d;%d' % colour for colour in colours]
            elif 'DEPTH_8' in depth:
                ink = ['38;5;%d' % (16 + 36 * round(r / 51) + 6 * round(g / 51) + round(b / 51)) for r, g, b in colours]
            else:
                return                                       # 16 colours or none: a still name
            parts = ['\x1b7']                                # save the cursor and the current colours
            for y, x, style in self._names:
                attrs = styles[style]
                back = attrs.bgcolor or ''
                if len(back) == 6 and all(char in '0123456789abcdefABCDEF' for char in back):
                    paper = ('48;2;%d;%d;%d' % (int(back[0:2], 16), int(back[2:4], 16), int(back[4:6], 16)) if 'DEPTH_24' in depth
                             else '48;5;%d' % (16 + 36 * round(int(back[0:2], 16) / 51) + 6 * round(int(back[2:4], 16) / 51)
                                               + round(int(back[4:6], 16) / 51)))
                elif not back or back in ('default', 'ansidefault'):
                    paper = '49'
                else:
                    continue
                parts.append('\x1b[%d;%dH\x1b[0;%s%sm' % (y + 1, x + 1, '1;' if attrs.bold else '', paper))
                parts.extend('\x1b[%sm%s' % (colour, letter) for colour, letter in zip(ink, NAME))
            parts.append('\x1b[0m\x1b8')                    # ... and put both back
            output.write_raw(''.join(parts))
            output.flush()
        except Exception:  # noqa: BLE001 - a decoration never breaks the session
            pass


def frame_count(theme):
    """Frames per second of a theme (0 for static ones), for the theme menu description."""
    interval = ANIMATED.get(theme)
    return 0 if not interval else int(math.floor(1 / interval))
