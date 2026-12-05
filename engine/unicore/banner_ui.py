"""A full-width band that announces what the session is doing on its own: the office at work, the ultra
mode, the agent learning something. Presentation only.

    terminal.announce(kind, title, detail='')

kind: 'office' and 'ultra' stay while the current task runs (or a few seconds when no task starts);
'learning' and 'compact' fade after a few seconds and also leave one line in the dialogue; any other kind
gets a neutral look and fades the same way. The band names the kind itself (ОФИС, УЛЬТРА, САМООБУЧЕНИЕ,
СЖАТИЕ), so `title` is the message ('3 исполнителя работают над задачей', 'запомнил: тесты — make test') and `detail` a quieter tail.
Safe to call from any thread: the state is guarded by a lock and redraws go through the app's loop.
Colours come from the current theme.
"""
import threading
import time

from .terminal_ui import THEMES, cells, clean, fit

# kind -> (glyph, label, sticky, seconds)
KINDS = {
    'office': ('◆', 'WORKFLOW', True, 4.0),
    'ultra': ('▲', 'PRO', True, 4.0),
    'learning': ('✦', 'САМООБУЧЕНИЕ', False, 6.0),
    'compact': ('◈', 'СЖАТИЕ', False, 6.0),
    'model': ('⇄', 'МОДЕЛЬ', False, 6.0),
    'update': ('⇪', 'ОБНОВЛЕНИЕ', False, 10.0),
    'selfpatch': ('✎', 'САМОУЛУЧШЕНИЕ КОДА', False, 12.0),
}
NEUTRAL = ('•', '', False, 5.0)
HINTS = {'office': '/routes — подробно', 'ultra': '/routes — подробно', 'learning': '/memory · /skills · /me',
         'compact': '/context', 'model': '/models · F4', 'update': '/git-update', 'selfpatch': '/self patch'}
LINE_MARKS = {'learning': '✦ ', 'compact': '◈ ', 'model': '⇄ ', 'update': '⇪ ', 'selfpatch': '✎ '}     # the dialogue line left by a fading band
GRADIENT_STEPS = 14


def _parts(value):
    return [int(part) for part in value.split(';')]


def _hex(rgb):
    return '#' + ''.join(f'{max(0, min(255, round(v))):02x}' for v in rgb)


def _mix(a, b, share):
    return [x + (y - x) * share for x, y in zip(a, b)]


def band_colours(palette, kind):
    """Colours of the band for `kind` from the theme: the glow on the left fades into the background."""
    bg, text, accent, dim = (_parts(palette[key]) for key in ('background', 'text', 'accent', 'dim'))
    if kind in ('office', 'ultra'):
        strong = 0.42 if kind == 'ultra' else 0.30
        return {'chip': accent, 'chip_text': bg, 'edge': accent, 'title': text, 'detail': _mix(text, accent, 0.35),
                'left': _mix(bg, accent, strong), 'right': _mix(bg, accent, 0.06)}
    if kind == 'learning':
        return {'chip': text, 'chip_text': bg, 'edge': text, 'title': text, 'detail': dim,
                'left': _mix(bg, text, 0.22), 'right': _mix(bg, text, 0.04)}
    if kind in ('update', 'selfpatch'):
        tone = _mix(accent, text, 0.25)
        return {'chip': tone, 'chip_text': bg, 'edge': tone, 'title': text, 'detail': _mix(text, accent, 0.35),
                'left': _mix(bg, tone, 0.32), 'right': _mix(bg, tone, 0.05)}
    if kind == 'compact':
        tone = _mix(dim, accent, 0.45)
        return {'chip': tone, 'chip_text': bg, 'edge': tone, 'title': text, 'detail': dim,
                'left': _mix(bg, tone, 0.35), 'right': _mix(bg, tone, 0.05)}
    return {'chip': dim, 'chip_text': bg, 'edge': dim, 'title': text, 'detail': dim,
            'left': _mix(bg, dim, 0.25), 'right': _mix(bg, dim, 0.05)}


def band_styles(palette, kind):
    """(edge, chip, title, detail, band) style strings at the left end of the band."""
    c = band_colours(palette, kind)
    band = _hex(c['left'])
    return (f"bg:{band} {_hex(c['edge'])}", f"bg:{_hex(c['chip'])} {_hex(c['chip_text'])} bold",
            f"bg:{band} {_hex(c['title'])} bold", f"bg:{band} {_hex(c['detail'])}", f'bg:{band}')


class AnnounceMixin:
    def _announce_state(self):
        state = self.__dict__.get('_announce')
        if state is None:
            state = self.__dict__.setdefault('_announce', {'lock': threading.Lock(), 'band': None, 'lines': []})
        return state

    def announce(self, kind, title, detail='', *, log=True):
        """Show the band; thread-safe. Returns True when it was accepted."""
        kind = str(kind or '')
        glyph, label, sticky, seconds = KINDS.get(kind, NEUTRAL)
        title, detail = ' '.join(clean(str(title or '')).split())[:300], ' '.join(clean(str(detail or '')).split())[:300]
        if label and title.casefold() == label.casefold():
            title, detail = detail, ''          # callers may pass the kind's own name as the title
        if not title and not detail:
            return False
        state = self._announce_state()
        with state['lock']:
            state['band'] = {'kind': kind, 'glyph': glyph, 'label': label, 'title': title, 'detail': detail,
                             'sticky': sticky, 'until': time.monotonic() + seconds, 'seen_busy': False}
            if not sticky and log:          # log=False: the caller already wrote its own line
                words = (label.capitalize() + ' · ' if label else '') + ' · '.join(part for part in (title, detail) if part)
                state['lines'].append(LINE_MARKS.get(kind, '◆ ') + words)
                del state['lines'][:-20]
        self._announce_redraw(seconds)
        return True

    def _announce_redraw(self, seconds):
        """Redraw now and once the band may have faded; from any thread."""
        app, loop = getattr(self, 'app', None), getattr(self, 'loop', None)

        def on_loop():
            if not getattr(getattr(self, 'state', None), 'busy', True):
                self._flush_announced()
            if app is not None:
                app.invalidate()
                try:
                    loop.call_later(seconds + 0.1, app.invalidate)
                except (AttributeError, RuntimeError):
                    pass
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(on_loop)
                return
            except RuntimeError:
                pass
        if threading.current_thread() is threading.main_thread():
            on_loop()                        # no running interface loop (tests, before start)

    def _flush_announced(self):
        """Lines for the dialogue wait until no answer is being written, so they never split one."""
        state = self._announce_state()
        with state['lock']:
            lines, state['lines'] = state['lines'], []
        if lines and hasattr(self, 'notice'):
            self.notice('\n'.join(lines))

    def _band(self):
        state = self._announce_state()
        busy = bool(getattr(getattr(self, 'state', None), 'busy', False))
        with state['lock']:
            band = state['band']
            if band is None:
                return None
            if band['sticky'] and busy:
                band['seen_busy'] = True
                return dict(band)
            if (band['sticky'] and band['seen_busy']) or time.monotonic() >= band['until']:
                state['band'] = None
                return None
            return dict(band)

    def banner_visible(self):
        return self._band() is not None

    def _banner_rows(self, band, width):
        """The text pieces of the band: one row, or two when the detail does not fit beside the title."""
        head = ' ' + band['glyph'] + ' ' + band['label'] + ' ' if band['label'] else ' ' + band['glyph'] + ' '
        extra = band['detail']
        if band['kind'] == 'office':
            active = len(self.active_children()) if hasattr(self, 'active_children') else 0
            if active and 'в работе' not in band['title'] + extra:
                extra = (extra + ' · ' if extra else '') + str(active) + ' в работе'
        hint = HINTS.get(band['kind'], '')
        title = band['title'] or extra
        extra = extra if band['title'] else ''
        room = width - 1 - cells(head) - 2
        one = title + ('  ·  ' + extra if extra else '')
        if hint and cells(one) + 4 + cells(hint) <= room:
            return head, [(title, extra, hint)]
        if cells(one) <= room:
            return head, [(title, extra, '')]
        return head, [(fit(title, room).rstrip(), '', ''), ('', fit(extra, room).rstrip(), '')] if extra else [(fit(title, room).rstrip(), '', '')]

    def banner_height(self):
        band = self._band()
        if band is None:
            return 0
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        return len(self._banner_rows(band, width)[1])

    def banner_fragments(self):
        band = self._band()
        if band is None:
            return []
        width = self.app.output.get_size().columns if hasattr(self, 'app') else 80
        ui = getattr(self, 'ui', None)
        colours = band_colours(getattr(ui, 'palette', None) or THEMES['host'], band['kind'])
        head, rows = self._banner_rows(band, width)
        busy = bool(getattr(getattr(self, 'state', None), 'busy', False))
        if band['sticky'] and busy and int(time.monotonic() * 2) % 2:
            head = head.replace(band['glyph'], {'◆': '◇', '▲': '△'}.get(band['glyph'], band['glyph']), 1)   # a slow pulse while it works
        chip = f"bg:{_hex(colours['chip'])} {_hex(colours['chip_text'])} bold"

        def background(column):
            share = round(min(1.0, column / max(1, width * 0.8)) * GRADIENT_STEPS) / GRADIENT_STEPS
            return _hex(_mix(colours['left'], colours['right'], share))
        fragments = []
        for number, (title, extra, hint) in enumerate(rows):
            if number:
                fragments.append(('', '\n'))
            cells_ = [('edge', '▌')]
            cells_ += [('chip', char) for char in head] if number == 0 else [('fill', ' ')] * cells(head)
            cells_ += [('fill', ' ')] * 2 + [('title', char) for char in title]
            if extra:
                cells_ += [('detail', char) for char in (('  ·  ' if title else '') + extra)]
            tail = (hint + ' ') if hint else ''
            used = sum(cells(char) for _, char in cells_)
            cells_ += [('fill', ' ')] * max(0, width - used - cells(tail)) + [('detail', char) for char in tail]
            row, column = [], 0
            for role, char in cells_:
                if role == 'chip':
                    style = chip
                else:
                    fg = {'edge': colours['edge'], 'title': colours['title'], 'detail': colours['detail']}.get(role)
                    style = 'bg:' + background(column) + (' ' + _hex(fg) if fg else '') + (' bold' if role == 'title' else '')
                if row and row[-1][0] == style:
                    row[-1] = (style, row[-1][1] + char)
                else:
                    row.append((style, char))
                column += cells(char)
            fragments += row
        return fragments
