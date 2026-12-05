"""«Где работаем?» — the full-screen projects panel shown when [unicore] opens (and by /projects).

29.11, the owner: on the whole screen, in the colours of the theme; at most 9 project tiles in the middle, each with
the project's name and a short description; on «Серый» the tiles are white with black letters. Older projects are
under «Другие проекты»: one picked there takes the place of the tile used longest ago — the other tiles keep their
places (folders.tile_slots).

Keys: arrows (or h/j/k/l), 1–9 open a tile at once, Enter opens the highlighted one, Tab goes to the buttons under
the tiles, Esc stays in the current folder. Tiles and buttons also take a mouse click.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .terminal_ui import cells, fit

TILES = 9
GAP = 2


def _hex(rgb: str) -> str:
    return '#%02x%02x%02x' % tuple(int(part) for part in rgb.split(';'))


def _mix(a: str, b: str, share: float) -> str:
    x = [int(part) for part in a.split(';')]
    y = [int(part) for part in b.split(';')]
    return '#%02x%02x%02x' % tuple(round(p + (q - p) * share) for p, q in zip(x, y))


def colours(theme: str, palette: dict) -> dict:
    """Styles of the panel for a theme: page, title, hint, tile, tile title, tile quiet text, selected tile."""
    page, text, dim, accent = (_hex(palette[key]) for key in ('background', 'text', 'dim', 'accent'))
    if theme == 'grey':
        # «Серый»: white tiles with black letters; the highlighted one is framed and gets a black title strip
        tile, ink, quiet = '#ffffff', '#000000', '#4a4a4a'
        return {'page': f'bg:{page} fg:{text}', 'title': f'bg:{page} fg:#ffffff bold', 'hint': f'bg:{page} fg:{dim}',
                'tile': f'bg:{tile} fg:{ink}', 'tile.title': f'bg:{tile} fg:{ink} bold', 'tile.quiet': f'bg:{tile} fg:{quiet}',
                'tile.number': f'bg:{tile} fg:{quiet}',
                'pick': f'bg:{tile} fg:{ink}', 'pick.title': f'bg:#000000 fg:#ffffff bold', 'pick.quiet': f'bg:{tile} fg:{quiet}',
                'pick.number': f'bg:#000000 fg:#ffffff bold', 'frame': f'bg:{page} fg:#ffffff',
                'button': f'bg:{_mix(palette["background"], palette["text"], .16)} fg:{text}',
                'button.pick': 'bg:#ffffff fg:#000000 bold'}
    tile = _mix(palette['background'], palette['accent'], .16)
    return {'page': f'bg:{page} fg:{text}', 'title': f'bg:{page} fg:{accent} bold', 'hint': f'bg:{page} fg:{dim}',
            'tile': f'bg:{tile} fg:{text}', 'tile.title': f'bg:{tile} fg:{text} bold', 'tile.quiet': f'bg:{tile} fg:{dim}',
            'tile.number': f'bg:{tile} fg:{accent} bold',
            'pick': f'bg:{accent} fg:{page}', 'pick.title': f'bg:{accent} fg:{page} bold', 'pick.quiet': f'bg:{accent} fg:{page}',
            'pick.number': f'bg:{accent} fg:{page} bold', 'frame': f'bg:{page} fg:{accent}',
            'button': f'bg:{tile} fg:{text}', 'button.pick': f'bg:{accent} fg:{page} bold'}


# ------------------------------------------------------------------ what a tile says

_MARKUP = re.compile(r'[*_`>#\[\]]|!\[[^\]]*\]\([^)]*\)|\([^)]*\)$')


def describe(path: str, limit: int = 160) -> str:
    """One line about a project: the README's first sentence, else the package description, else what is inside."""
    folder = Path(path)
    heading = ''
    for name in ('README.md', 'readme.md', 'README.MD', 'Readme.md', 'README.txt', 'README', 'README.rst'):
        try:
            with open(folder / name, encoding='utf-8', errors='replace') as stream:
                head = stream.read(4096)
        except OSError:
            continue
        fence = False
        for line in head.splitlines():
            line = line.strip()
            if line.startswith('```'):
                fence = not fence
                continue
            if fence or not line or line.startswith(('<', '|', '---', '===', '[!', '![')):
                continue
            if line.startswith('#'):
                heading = heading or line.lstrip('#').strip()
                continue
            line = ' '.join(_MARKUP.sub('', line).split())
            if len(line) >= 3:
                return line[:limit]
        break
    for name, key in (('package.json', '"description"'), ('pyproject.toml', 'description')):
        try:
            text = (folder / name).read_text(encoding='utf-8', errors='replace')[:8192]
        except OSError:
            continue
        found = re.search(re.escape(key) + r'\s*[:=]\s*"([^"]{3,200})"', text)
        if found:
            return found.group(1)[:limit]
    if heading and heading.casefold() != folder.name.casefold():
        return heading[:limit]
    try:
        names = [entry.name for entry in os.scandir(folder) if not entry.name.startswith('.')][:200]
    except OSError:
        return 'папка недоступна'
    if not names:
        return 'пустая папка'
    kinds = {'.py': 'Python', '.ts': 'TypeScript', '.tsx': 'TypeScript', '.js': 'JavaScript', '.go': 'Go',
             '.rs': 'Rust', '.java': 'Java', '.kt': 'Kotlin', '.swift': 'Swift', '.cs': 'C#', '.cpp': 'C++',
             '.c': 'C', '.rb': 'Ruby', '.php': 'PHP', '.html': 'HTML', '.md': 'Markdown'}
    seen = []
    for name in names:
        kind = kinds.get(os.path.splitext(name)[1].lower())
        if kind and kind not in seen:
            seen.append(kind)
    count = len(names)
    files = '%d %s' % (count, 'файл' if count % 10 == 1 and count % 100 != 11 else
                       'файла' if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14 else 'файлов')
    return (', '.join(seen[:3]) + ' · ' if seen else '') + files


def ago(at) -> str:
    if not at:
        return ''
    seconds = max(0, time.time() - float(at))
    if seconds < 3600:
        return 'только что'
    if seconds < 86400:
        return '%d ч назад' % (seconds // 3600)
    days = int(seconds // 86400)
    if days == 1:
        return 'вчера'
    if days < 30:
        return '%d дн назад' % days
    return '%d мес назад' % (days // 30)


def _wrap(text: str, width: int, lines: int) -> list[str]:
    words, out, line = text.split(), [], ''
    for word in words:
        candidate = (line + ' ' + word).strip()
        if cells(candidate) <= width:
            line = candidate
            continue
        out.append(line)
        line = word
        if len(out) == lines:
            break
    if len(out) < lines and line:
        out.append(line)
    if len(out) == lines and ' '.join(out) != ' '.join(words):
        out[-1] = fit(out[-1] + ' …', width).rstrip()
        if not out[-1].endswith('…'):
            out[-1] = fit(out[-1], max(1, width - 1)).rstrip() + '…'
    return (out + [''] * lines)[:lines]


# ------------------------------------------------------------------ the panel

class Panel:
    """State and drawing of the panel; `tui` gives the theme, the project, the actions."""

    def __init__(self, tui, tiles, others, test_project=None):
        self.tui = tui
        self.tiles = tiles                  # [(path, who, at, description)] in slot order, at most 9
        self.others = others                # [(path, who)] not on a tile
        self.test_project = test_project
        current = os.path.realpath(str(tui.project))
        here = [i for i, tile in enumerate(tiles) if os.path.realpath(tile[0]) == current]
        self.index = here[0] if here else 0
        self.buttons = self._buttons()
        self.window = None

    def _buttons(self):
        here = os.path.basename(str(self.tui.project).rstrip('/\\')) or str(self.tui.project)
        items = [('path', '+ Добавить папку проекта'), ('sessions', 'Выбрать сессию')]   # 2.12
        if self.others:
            items.append(('others', 'Другие проекты (%d)' % len(self.others)))
        if self.test_project and not any(os.path.realpath(t[0]) == os.path.realpath(self.test_project) for t in self.tiles):
            items.append(('test', 'Тестовый проект'))
        items.append(('stay', 'Остаться в «%s»' % fit(here, 24).rstrip()))
        return items

    # geometry for the current terminal size
    def layout(self, columns, rows):
        count = max(1, len(self.tiles))
        per_row = 3 if columns >= 3 * 30 + 2 * GAP + 4 else 2 if columns >= 2 * 26 + GAP + 4 else 1
        per_row = min(per_row, count)
        width = min(38, (columns - 4 - (per_row - 1) * GAP) // per_row)
        lines = -(-count // per_row)
        height = 6 if rows >= lines * 7 + 12 else 5 if rows >= lines * 6 + 10 else 4 if rows >= lines * 5 + 9 else 3
        return per_row, max(12, width), height

    def move(self, dx, dy):
        size = self.tui.app.output.get_size()
        per_row, _, _ = self.layout(size.columns, size.rows)
        tiles, buttons = len(self.tiles), len(self.buttons)
        if self.index >= tiles:                         # on the buttons
            spot = self.index - tiles
            if dy < 0 and tiles:
                self.index = min(tiles - 1, (-(-tiles // per_row) - 1) * per_row + min(spot, per_row - 1))
            elif dx:
                self.index = tiles + (spot + dx) % buttons
            return
        row, column = divmod(self.index, per_row)
        if dx:
            self.index = max(0, min(tiles - 1, self.index + dx))
        elif dy > 0:
            below = self.index + per_row
            self.index = below if below < tiles else tiles      # past the last row: the first button
        elif dy < 0 and row:
            self.index -= per_row

    def fragments(self):
        size = self.tui.app.output.get_size()
        columns, rows = size.columns, size.rows
        style = colours(getattr(self.tui.ui, 'shown_theme', 'unicore'), self.tui.ui.palette)
        per_row, width, height = self.layout(columns, rows)
        grid = per_row * width + (per_row - 1) * GAP
        left = max(0, (columns - grid) // 2)
        out = []
        body_lines = 3 + -(-max(1, len(self.tiles)) // per_row) * (height + 1) + 2 + 2
        top = max(0, (rows - body_lines) // 2)

        count = [0]

        def line(parts=()):
            out.extend(parts)
            out.append((style['page'], '\n'))
            count[0] += 1

        for _ in range(top):
            line()
        title = 'Где работаем?'
        line([(style['page'], ' ' * max(0, (columns - cells(title)) // 2)), (style['title'], title)])
        hint = ('↑↓←→ — выбрать · 1–%d — открыть сразу · Enter — открыть · Tab — кнопки · Esc — остаться'
                % max(1, len(self.tiles)) if columns >= 96 else 'стрелки · 1–9 · Enter · Esc')
        line([(style['page'], ' ' * max(0, (columns - cells(hint)) // 2)), (style['hint'], hint)])
        line()
        if not self.tiles:
            note = 'Проектов ещё нет — нажмите «+ Добавить папку проекта» или выберите тестовый проект.'
            line([(style['page'], ' ' * max(0, (columns - cells(note)) // 2)), (style['hint'], note)])
            line()
        for start in range(0, len(self.tiles), per_row):
            row = list(enumerate(self.tiles))[start:start + per_row]
            body = [self._tile_lines(number, tile, width, height) for number, tile in row]
            if start <= self.index < start + per_row:
                self._cursor = count[0]                  # a small screen scrolls to the highlighted tile
            for depth in range(height):
                parts = [(style['page'], ' ' * left)]
                for spot, (number, _) in enumerate(row):
                    if spot:
                        parts.append((style['page'], ' ' * GAP))
                    picked = number == self.index
                    handler = self._click(number)
                    for role, text in body[spot][depth]:
                        parts.append((style[('pick' if picked else 'tile') + role], text, handler))
                line(parts)
            line()
        # the buttons
        if self.index >= len(self.tiles):
            self._cursor = count[0]
        labels = [' %s ' % label for _, label in self.buttons]
        total = sum(cells(label) for label in labels) + GAP * (len(labels) - 1)
        if total <= columns - 2:
            parts = [(style['page'], ' ' * max(0, (columns - total) // 2))]
            for spot, label in enumerate(labels):
                if spot:
                    parts.append((style['page'], ' ' * GAP))
                picked = self.index == len(self.tiles) + spot
                parts.append((style['button.pick' if picked else 'button'], label, self._click(len(self.tiles) + spot)))
            line(parts)
        else:                                            # a narrow screen: one button per line
            for spot, label in enumerate(labels):
                picked = self.index == len(self.tiles) + spot
                line([(style['page'], ' ' * max(0, (columns - cells(label)) // 2)),
                      (style['button.pick' if picked else 'button'], label, self._click(len(self.tiles) + spot))])
        line()
        shared = 'Сессии, память, навыки и этот список общие с HOST.'
        if columns >= cells(shared) + 2:
            line([(style['page'], ' ' * max(0, (columns - cells(shared)) // 2)), (style['hint'], shared)])
        if out and out[-1][1] == '\n':
            out.pop()
        return out

    def _tile_lines(self, number, tile, width, height):
        """height lines of (role, text), each exactly `width` cells: number and name, description, when/where."""
        path, who, at, description = tile
        name = os.path.basename(path.rstrip('/\\')) or path
        if self.test_project and os.path.realpath(path) == os.path.realpath(self.test_project):
            name = 'Тестовый проект'
        inner = width - 2
        head = [('.number', ' %d ' % (number + 1)), ('.title', fit(' ' + name, width - 3))]
        tags = [part for part in (ago(at), 'из HOST' if who == 'host' else '',
                                  'сейчас' if os.path.realpath(path) == os.path.realpath(str(self.tui.project)) else '') if part]
        meta = [('.quiet', ' ' + fit(' · '.join(tags), inner) + ' ')]
        blank = [('', ' ' * width)]
        padded = height >= 5
        words = max(1, height - 2 - padded)
        about = [[('', ' ' + fit(text, inner) + ' ')] for text in _wrap(description, inner, words)]
        lines = ([blank] if padded else []) + [head, *about, meta]
        return (lines + [blank] * height)[:height]

    def _click(self, index):
        from prompt_toolkit.mouse_events import MouseEventType

        def handler(event):
            if event.event_type == MouseEventType.MOUSE_UP:
                self.index = index
                self.activate()
                return None
            return NotImplemented
        return handler

    def activate(self):
        if self.index < len(self.tiles):
            self.tui.panel_open_folder(self.tiles[self.index][0])
            return
        action = self.buttons[self.index - len(self.tiles)][0]
        if action == 'stay':
            self.tui.panel_stay()
        elif action == 'path':
            self.tui.project_path_dialog()
        elif action == 'sessions':
            self.tui.projects_panel = None
            self.tui.close_theme_picker()
            self.tui.open_navigation('sessions', simple=True)      # straight into a saved conversation
        elif action == 'test':
            self.tui.panel_open_folder(self.test_project)
        elif action == 'others':
            self.tui.panel_others(self.others)

    def container(self):
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Window
        from prompt_toolkit.layout.controls import FormattedTextControl

        keys = KeyBindings()

        def go(dx, dy):
            def handler(event):
                self.move(dx, dy)
                self.tui.app.invalidate()
            return handler
        for key, step in (('left', (-1, 0)), ('right', (1, 0)), ('up', (0, -1)), ('down', (0, 1)),
                          ('h', (-1, 0)), ('l', (1, 0)), ('k', (0, -1)), ('j', (0, 1))):
            keys.add(key)(go(*step))

        @keys.add('tab')
        def _(event):
            tiles = len(self.tiles)
            self.index = tiles if self.index < tiles else (self.index + 1 - tiles) % len(self.buttons) + tiles
            self.tui.app.invalidate()

        @keys.add('s-tab')
        def _(event):
            self.index = self.index - 1 if self.index > 0 else len(self.tiles) + len(self.buttons) - 1
            self.tui.app.invalidate()

        @keys.add('enter')
        @keys.add(' ')
        def _(event):
            self.activate()

        for digit in range(1, 10):
            def pick(event, number=digit - 1):
                if number < len(self.tiles):
                    self.index = number
                    self.activate()
            keys.add(str(digit))(pick)

        @keys.add('escape', eager=True)
        @keys.add('q')
        @keys.add('й')
        def _(event):
            self.tui.panel_stay()

        from prompt_toolkit.data_structures import Point
        control = FormattedTextControl(self.fragments, focusable=True, key_bindings=keys, show_cursor=False,
                                       get_cursor_position=lambda: Point(0, getattr(self, '_cursor', 0)))
        self.window = Window(control, style=lambda: colours(getattr(self.tui.ui, 'shown_theme', 'unicore'),
                                                            self.tui.ui.palette)['page'], wrap_lines=False)
        return self.window
