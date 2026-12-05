""
import codecs
import unicodedata


def char_width(ch):
    if unicodedata.combining(ch) or ch in '​‌‍︎️':
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


class Screen:
    def __init__(self, columns=120, rows=40, *, history=2000, respond=None):
        self.columns, self.rows = columns, rows
        self.history_limit = history
        self.respond = respond
        self.history = []
        self.modes = set()
        self._decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self._state = 'ground'
        self._buffer = ''
        self.reset()

    # --- state -------------------------------------------------------------------------------------------
    def reset(self):
        self.lines = [self._blank() for _ in range(self.rows)]
        self._main = None
        self.x = self.y = 0
        self.top, self.bottom = 0, self.rows - 1
        self.wrap_pending = False
        self.saved = (0, 0)
        self.modes.discard('alternate')

    def _blank(self):
        return [' '] * self.columns

    @property
    def display(self):
        return [''.join(cell for cell in line).rstrip() for line in self.lines]

    def text(self):
        return '\n'.join(self.display)

    # --- input -------------------------------------------------------------------------------------------
    def feed(self, data):
        text = self._decoder.decode(data) if isinstance(data, (bytes, bytearray)) else data
        for ch in text:
            self._step(ch)

    def _step(self, ch):
        state = self._state
        if state == 'ground':
            if ch == '\x1b':
                self._state, self._buffer = 'escape', ''
            elif ch < ' ' or ch == '\x7f':
                self._control(ch)
            else:
                self._print(ch)
        elif state == 'escape':
            if ch == '[':
                self._state, self._buffer = 'csi', ''
            elif ch == ']':
                self._state, self._buffer = 'osc', ''
            elif ch in 'PX^_':
                self._state, self._buffer = 'string', ''
            elif ch in '()*+-./#%':
                self._state = 'charset'
            else:
                self._state = 'ground'
                self._escape(ch)
        elif state == 'charset':
            self._state = 'ground'
        elif state == 'csi':
            if '\x40' <= ch <= '\x7e':
                self._state = 'ground'
                self._csi(self._buffer, ch)
            elif ch == '\x1b':
                self._state, self._buffer = 'escape', ''
            elif len(self._buffer) < 64:
                self._buffer += ch
        elif state in ('osc', 'string'):
            if ch == '\x07' or (ch == '\\' and self._buffer.endswith('\x1b')):
                if state == 'osc':
                    self._osc(self._buffer.rstrip('\x1b'))
                self._state = 'ground'
            elif len(self._buffer) < 4096:
                self._buffer += ch

    def _answer(self, data):
        if self.respond is not None:
            try:
                self.respond(data.encode('ascii'))
            except Exception:
                pass

    def _osc(self, body):
        number, _, value = body.partition(';')
        if number in ('10', '11') and value == '?':       # foreground / background colour queries
            colour = 'rgb:cccc/cccc/cccc' if number == '10' else 'rgb:0c0c/0c0c/0c0c'
            self._answer('\x1b]' + number + ';' + colour + '\x1b\\')

    def _control(self, ch):
        if ch == '\r':
            self.x, self.wrap_pending = 0, False
        elif ch in '\n\x0b\x0c':
            self._linefeed()
        elif ch == '\b':
            self.x, self.wrap_pending = max(0, self.x - 1), False
        elif ch == '\t':
            self.x = min(self.columns - 1, (self.x // 8 + 1) * 8)

    def _escape(self, ch):
        if ch == '7':
            self.saved = (self.x, self.y)
        elif ch == '8':
            self.x, self.y = self.saved
        elif ch == 'D':
            self._linefeed()
        elif ch == 'E':
            self.x = 0
            self._linefeed()
        elif ch == 'M':
            if self.y == self.top:
                self._scroll_down(1)
            else:
                self.y = max(0, self.y - 1)
        elif ch == 'c':
            self.reset()

    def _print(self, ch):
        width = char_width(ch)
        if width == 0:
            column = self.x if self.wrap_pending else self.x - 1
            if column >= 0:
                self.lines[self.y][column] += ch
            return
        if self.wrap_pending or self.x + width > self.columns:
            self.x = 0
            self._linefeed()
        self.wrap_pending = False
        line = self.lines[self.y]
        line[self.x] = ch
        if width == 2 and self.x + 1 < self.columns:
            line[self.x + 1] = ''
        self.x += width
        if self.x >= self.columns:
            self.x = self.columns - 1
            self.wrap_pending = True

    def _linefeed(self):
        self.wrap_pending = False
        if self.y == self.bottom:
            self._scroll_up(1)
        elif self.y < self.rows - 1:
            self.y += 1

    def _scroll_up(self, count):
        for _ in range(count):
            gone = self.lines.pop(self.top)
            if self.top == 0 and 'alternate' not in self.modes:
                self.history.append(''.join(gone).rstrip())
                if len(self.history) > self.history_limit:
                    del self.history[:len(self.history) - self.history_limit]
            self.lines.insert(self.bottom, self._blank())

    def _scroll_down(self, count):
        for _ in range(count):
            del self.lines[self.bottom]
            self.lines.insert(self.top, self._blank())

    def _csi(self, raw, final):
        private = raw[:1] if raw[:1] in '?<>=' else ''
        body = raw[len(private):].rstrip(' !"#$%&\'()*+,-./')
        intermediate = raw[len(private) + len(body):]
        try:
            params = [int(p) if p else 0 for p in body.replace(':', ';').split(';')] if body else []
        except ValueError:
            return
        first = params[0] if params else 0
        n = max(1, first)
        if intermediate:
            if final == 'p' and intermediate == '$' and private == '?':     # DECRQM: mode not recognised
                self._answer('\x1b[?%d;0$y' % first)
            return
        if private == '?':
            if final in 'hl':
                for mode in params:
                    self._mode(mode, final == 'h')
            return
        if private in ('>', '<', '='):
            return
        self.wrap_pending = False
        if final == 'A':
            self.y = max(self.top if self.y >= self.top else 0, self.y - n)
        elif final in 'Be':
            self.y = min(self.bottom if self.y <= self.bottom else self.rows - 1, self.y + n)
        elif final in 'Ca':
            self.x = min(self.columns - 1, self.x + n)
        elif final == 'D':
            self.x = max(0, self.x - n)
        elif final == 'E':
            self.x, self.y = 0, min(self.rows - 1, self.y + n)
        elif final == 'F':
            self.x, self.y = 0, max(0, self.y - n)
        elif final in 'G`':
            self.x = min(self.columns - 1, n - 1)
        elif final == 'd':
            self.y = min(self.rows - 1, n - 1)
        elif final in 'Hf':
            row = params[0] if params else 1
            column = params[1] if len(params) > 1 else 1
            self.y = min(self.rows - 1, max(1, row) - 1)
            self.x = min(self.columns - 1, max(1, column) - 1)
        elif final == 'J':
            if first == 0:
                self._erase_line(self.y, self.x, self.columns)
                for row in range(self.y + 1, self.rows):
                    self.lines[row] = self._blank()
            elif first == 1:
                for row in range(0, self.y):
                    self.lines[row] = self._blank()
                self._erase_line(self.y, 0, self.x + 1)
            elif first in (2, 3):
                self.lines = [self._blank() for _ in range(self.rows)]
        elif final == 'K':
            if first == 0:
                self._erase_line(self.y, self.x, self.columns)
            elif first == 1:
                self._erase_line(self.y, 0, self.x + 1)
            else:
                self.lines[self.y] = self._blank()
        elif final == 'X':
            self._erase_line(self.y, self.x, min(self.columns, self.x + n))
        elif final == 'P':
            line = self.lines[self.y]
            del line[self.x:self.x + n]
            line.extend([' '] * (self.columns - len(line)))
        elif final == '@':
            line = self.lines[self.y]
            line[self.x:self.x] = [' '] * n
            del line[self.columns:]
        elif final == 'L' and self.top <= self.y <= self.bottom:
            for _ in range(n):
                del self.lines[self.bottom]
                self.lines.insert(self.y, self._blank())
        elif final == 'M' and self.top <= self.y <= self.bottom:
            for _ in range(n):
                del self.lines[self.y]
                self.lines.insert(self.bottom, self._blank())
        elif final == 'S':
            self._scroll_up(n)
        elif final == 'T':
            self._scroll_down(n)
        elif final == 'r':
            top = (params[0] if params and params[0] else 1) - 1
            bottom = (params[1] if len(params) > 1 and params[1] else self.rows) - 1
            if 0 <= top < bottom < self.rows:
                self.top, self.bottom = top, bottom
                self.x = self.y = 0
        elif final == 's':
            self.saved = (self.x, self.y)
        elif final == 'u':
            self.x, self.y = self.saved
        elif final == 'n' and first == 6:
            self._answer('\x1b[%d;%dR' % (self.y + 1, self.x + 1))
        elif final == 'n' and first == 5:
            self._answer('\x1b[0n')
        elif final == 'c' and first == 0:
            self._answer('\x1b[?62;22c')

    def _erase_line(self, row, start, end):
        line = self.lines[row]
        for column in range(max(0, start), min(self.columns, end)):
            line[column] = ' '

    def _mode(self, mode, on):
        if mode in (47, 1047, 1049):
            if on and 'alternate' not in self.modes:
                self._main = (self.lines, self.x, self.y)
                self.lines = [self._blank() for _ in range(self.rows)]
                self.modes.add('alternate')
            elif not on and 'alternate' in self.modes:
                self.lines, self.x, self.y = self._main
                self._main = None
                self.modes.discard('alternate')
        elif mode == 2004:
            (self.modes.add if on else self.modes.discard)('bracketed_paste')
        elif mode == 25:
            (self.modes.discard if on else self.modes.add)('cursor_hidden')
