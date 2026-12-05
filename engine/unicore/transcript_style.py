"""Display-only styling of the dialogue (same characters, different classes) and its left "thread" rail.

The transcript stays plain text (export, copy and tests see the same characters). The lexer assigns
style classes per line; ``rail`` gives a two-cell prefix per visual line: a bright bar beside your
messages, a thin line beside the answer, a heavy bar beside recovery cards.
"""
import functools
import re

from prompt_toolkit.lexers import Lexer

from .live_thoughts import BODY as THOUGHT, THINK

USER = 'Вы › '
AGENT = '[unicore] › '
TOOL = '  ▸ '
CARD = '━━ '
SYSTEM = '◆ '     # a short line from the interface itself (e.g. the office was switched on)
SYSTEM_MARKS = (SYSTEM, '✦ ', '◈ ')     # ... and from announce(): learning, compaction
HINT = 'hint: '   # keys worth knowing right now (hints_ui.py); never part of a copied answer
LABELS = ('Что произошло:', 'Техническая причина:', 'Что известно:', 'Что неизвестно:', 'Следующий шаг:')
INLINE = re.compile(r'(`[^`\n]+`|\*\*[^*\n]+\*\*)')
HEADING = re.compile(r'^(#{1,6} )(.*)$')
BULLET = re.compile(r'^(\s*)([-*+•]|\d{1,3}[.)])( .*)$')
TABLE_RULE = re.compile(r'^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$')
DIFF = '    ┊'      # a changed file's lines under its step (+ added, − removed); not part of the answer
STEP = ('  ◐ ', '  ✓ ', '  ✗ ')     # a step of the agent: running, done, failed («  ✓ Правка      calc.py +2 −1 · 0,3 с»)
TOOLS = (TOOL,) + STEP               # every line that is a step, not the answer (copy leaves them out)
STEP_PAD = 13                        # the verbs line up in a column


STEP_KINDS = {'Чтение': 'path', 'Правка': 'path', 'Новый файл': 'path', 'Список файлов': 'path',
              'Команда': 'cmd', 'Фоновая команда': 'cmd', 'Вывод фоновой команды': 'cmd', 'Остановка фоновой команды': 'cmd',
              'Поиск': 'query', 'Поиск в сети': 'query', 'Прошлые сессии': 'query', 'Веб-страница': 'path'}


def step_line(mark, line, extras=''):
    """'  ✓ Правка      calc.py +2 −1 · 0,3 с' from intent_line's 'Правка · calc.py'; the same verb column for all."""
    verb, sep, rest = line.partition(' · ')
    body = verb if not sep else (verb.ljust(STEP_PAD) + ' ' + rest) if len(verb) <= STEP_PAD else verb + '  ' + rest
    return '  ' + mark + ' ' + body + extras


def seconds_text(value):
    """0,3 с · 12 с · 1:05 (a Russian decimal comma)."""
    if value < 10:
        return ('%.1f' % value).replace('.', ',') + ' с'
    if value < 60:
        return '%d с' % value
    return '%d:%02d' % (value // 60, value % 60)


def _pairs(name, args):
    if not isinstance(args, dict):
        return []
    if name == 'edit_file':
        pairs = [(args.get('old_text'), args.get('new_text'))]
    elif name == 'multi_edit' and isinstance(args.get('edits'), list):
        pairs = [(e.get('old_text'), e.get('new_text')) for e in args['edits'] if isinstance(e, dict)]
    elif name == 'write_file':
        pairs = [('', args.get('content'))]
    else:
        pairs = []
    return [(old, new) for old, new in pairs if isinstance(old, str) and isinstance(new, str)]


def change_counts(name, args):
    """(added, removed) lines of an edit, from its arguments."""
    import difflib
    added = removed = 0
    for old, new in _pairs(name, args):
        for line in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm='', n=0):
            if line.startswith(('---', '+++', '@@')):
                continue
            added += line.startswith('+')
            removed += line.startswith('-')
    return added, removed


def _first_line(content, piece):
    """The line number in `content` where `piece` starts (1-based), or None."""
    if not isinstance(content, str) or not piece:
        return None
    at = content.find(piece)
    return None if at < 0 else content.count('\n', 0, at) + 1


def edit_positions(name, args, content):
    """Per replaced piece of an edit: (its line in the file before the edit, its line after all the pieces) or
    None when unknown. Taken BEFORE the edit is made: the old text is still there, and it is unique."""
    pairs = _pairs(name, args)
    before = [_first_line(content, old) for old, _ in pairs]
    out = []
    for index, (old, new) in enumerate(pairs):
        if before[index] is None:
            out.append(None)
            continue
        shift = sum(len(other_new.splitlines()) - len(other_old.splitlines())
                    for other, (other_old, other_new) in enumerate(pairs)
                    if other != index and before[other] is not None and before[other] < before[index])
        out.append((before[index], before[index] + shift))
    return out


def diff_lines(name, args, limit=12, positions=None, width=72):
    """Dialogue lines of a small panel that shows what an edit changed:
    «    ┊+   42 │ text» / «    ┊−   42 │ text», at most `limit` lines, text cut to `width` cells.
    `positions` (edit_positions, taken before the edit) gives the real line numbers: removed lines carry the old
    number, added and unchanged ones the new. A new file counts from 1; unknown positions leave the column empty."""
    import difflib
    import re
    rows = []
    for index, (old, new) in enumerate(_pairs(name, args)):
        place = (1, 1) if name == 'write_file' else positions[index] if positions and index < len(positions) else None
        old_number = new_number = None
        ended = False
        for line in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm='', n=1):
            if line.startswith(('---', '+++')):
                continue
            if line.startswith('@@'):
                match = re.match(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))?', line)
                if place is not None and match:
                    old_start, old_count = int(match.group(1)), int(match.group(2) or 1)
                    new_start, new_count = int(match.group(3)), int(match.group(4) or 1)
                    old_number = place[0] + old_start - (1 if old_count else 0)
                    new_number = place[1] + new_start - (1 if new_count else 0)
                if ended:
                    rows.append((' ', '', '⋯'))
                ended = True
                continue
            kind = line[:1]
            mark = {'+': '+', '-': '−'}.get(kind, ' ')
            shown = old_number if kind == '-' else new_number
            rows.append((mark, '' if shown is None else str(shown), line[1:].replace('\t', '    ')))
            if old_number is not None:
                if kind != '+':
                    old_number += 1
                if kind != '-':
                    new_number += 1
    if not rows:
        return []
    more = len(rows) - limit
    rows = rows[:limit]
    tail = ''
    if more > 0:
        tail = '▸ ещё ' + str(more) + ' строк — щелчок разворачивает · /diff ' + str(args.get('path', '') if isinstance(args, dict) else '')
        if cells_of(tail) > width:
            tail = '▸ ещё ' + str(more) + ' строк — щелчок разворачивает'
    width = max(8, min(width, max([cells_of(text) for _, _, text in rows] + [cells_of(tail)])))
    out = []
    for mark, number, text in rows:
        if cells_of(text) > width:
            while cells_of(text) > width - 1:
                text = text[:-1]
            text += '…'
        out.append(DIFF + mark + ' ' + number.rjust(4) + ' │ ' + text + ' ' * (width - cells_of(text)) + ' ')
    if tail:
        out.append(DIFF + '  ' + ' ' * 4 + '   ' + tail + ' ' * max(0, width - cells_of(tail)) + ' ')
    return out


def table_fragments(line):
    """A pipe table drawn with box lines; the same number of cells (selection maps 1:1)."""
    if TABLE_RULE.match(line):
        body = ''.join('─' if c in '-:' else ('┼' if c == '|' else c) for c in line)
        if body.startswith('┼'):
            body = '├' + body[1:]
        if body.endswith('┼'):
            body = body[:-1] + '┤'
        return [('class:transcript.table', body)]
    parts = []
    for piece in re.split(r'(\|)', line):
        parts += [('class:transcript.table', '│')] if piece == '|' else inline(piece)
    return parts


_LEXERS = {}


def _code_lexer(lang):
    lang = (lang or '').strip().lower()
    if not lang or not re.fullmatch(r'[a-z0-9_+#.-]{1,20}', lang):
        return None
    if lang not in _LEXERS:
        try:
            from pygments.lexers import get_lexer_by_name
            _LEXERS[lang] = get_lexer_by_name(lang, stripnl=False, ensurenl=False)
        except Exception:  # noqa: BLE001 - unknown language: plain code
            _LEXERS[lang] = None
    return _LEXERS[lang]


CODE_WIDTH = 100      # a code panel is at most this wide; longer lines simply run past it


def _pad(fragments, width, line):
    """The line's fragments and, after them, panel-coloured cells up to `width` (past the text: selection and the
    cursor never reach them, Document clamps a column to the line)."""
    missing = (width or 0) - cells_of(line)
    return fragments + [('class:transcript.code', ' ' * missing)] if missing > 0 else fragments


def code_fragments(line, lang):
    """One code line with syntax colours (pygments, per line); the same characters. Remembered: a frame used to
    run pygments over every visible code line again (2.12, the frame rate)."""
    return list(_code_fragments(line, lang))


@functools.lru_cache(maxsize=8192)
def _code_fragments(line, lang):
    return tuple(_highlight(line, lang))


def _highlight(line, lang):
    lexer = _code_lexer(lang)
    if lexer is None or not line.strip():
        return [('class:transcript.code', line)]
    try:
        from pygments.token import Comment, Keyword, Name, Number, String, Operator
    except Exception:  # noqa: BLE001
        return [('class:transcript.code', line)]
    parts = []
    try:
        for kind, value in lexer.get_tokens(line):
            if kind in Comment:
                style = 'class:transcript.code.com'
            elif kind in Keyword or kind in Operator.Word:
                style = 'class:transcript.code.kw'
            elif kind in String:
                style = 'class:transcript.code.str'
            elif kind in Number:
                style = 'class:transcript.code.num'
            elif kind in Name.Function or kind in Name.Class or kind in Name.Decorator:
                style = 'class:transcript.code.fn'
            elif kind in Name.Builtin:
                style = 'class:transcript.code.bi'
            else:
                style = 'class:transcript.code'
            parts.append((style, value))
    except Exception:  # noqa: BLE001
        return [('class:transcript.code', line)]
    text = ''.join(value for _, value in parts)
    return parts if text == line else [('class:transcript.code', line)]


def inline(text, base=''):
    """`code` and **bold** keep their characters; markers are dimmed, the span is styled."""
    parts = []
    for piece in INLINE.split(text):
        if not piece:
            continue
        if piece.startswith('`') and piece.endswith('`') and len(piece) > 2:
            parts += [('class:transcript.inline.tick', '`'), ('class:transcript.inline.code', piece[1:-1]), ('class:transcript.inline.tick', '`')]
        elif piece.startswith('**') and piece.endswith('**') and len(piece) > 4:
            parts += [('class:transcript.inline.mark', '**'), ('class:transcript.strong', piece[2:-2]), ('class:transcript.inline.mark', '**')]
        else:
            parts.append((base, piece))
    return parts


def cells_of(text):
    from .terminal_ui import cells
    return cells(text)


def markdown(line):
    """Fragments of one line of an answer: headings, list marks, tables and quotes stand out; same characters."""
    match = HEADING.match(line)
    if match:
        return [('class:transcript.heading.mark', match.group(1)), ('class:transcript.heading', match.group(2))]
    if line.startswith('|') and line.rstrip().endswith('|'):
        return table_fragments(line)
    if line.startswith('> ') or line == '>':
        return [('class:transcript.quote.mark', line[:1]), ('class:transcript.quote', line[1:])]
    match = BULLET.match(line)
    if match:
        return [('', match.group(1)), ('class:transcript.bullet', match.group(2))] + inline(match.group(3))
    if line.strip() in ('---', '***', '___'):
        return [('class:transcript.table', '─' * len(line))]
    return inline(line)


def tool_fragments(line):
    """A step: «  ✓ Правка      calc.py +2 −1 · 0,3 с» — the mark coloured, the verb in its column, the extras quiet.
    Older lines «  ▸ Правка · calc.py ✓» (hooks, compaction, a resumed session) keep their own look."""
    import re
    if not line.startswith(STEP):
        body = line[len(TOOL):]
        end = []
        for mark, style in ((' ✓', 'class:transcript.tool.ok'), (' ✗', 'class:transcript.tool.fail')):
            if body.endswith(mark):
                body, end = body[:-len(mark)], [(style, mark)]
                break
        verb, sep, rest = body.partition(' · ')
        parts = [('class:transcript.tool.mark', TOOL), ('class:transcript.tool.verb', verb)]
        if sep:
            parts += [('class:transcript.tool.sep', sep), ('class:transcript.tool', rest)]
        return parts + end
    mark = line[2]
    style = {'◐': 'class:transcript.step.run', '✓': 'class:transcript.tool.ok', '✗': 'class:transcript.tool.fail'}[mark]
    body = line[4:]
    column = re.match(r'(\S+(?: \S+)*?)( {2,}|(?= · )|$)', body)
    cut = column.end() if column else 0
    parts = [('', '  '), (style, mark), ('', ' '), ('class:transcript.step.verb', body[:cut])]
    # The colour says what the step touched: a file (where), a terminal command, a search.
    what = 'class:transcript.step.' + STEP_KINDS.get(body[:cut].strip(), 'target')
    if mark == '◐':
        what += ' bold'
    target, sep, extras = body[cut:].partition(' · ')
    for piece in re.split(r'( \+\d+(?= |$)| −\d+(?= |$))', target):
        if piece:
            parts.append(('class:diff.add' if piece.startswith(' +') else 'class:diff.del' if piece.startswith(' −') else what, piece))
    while sep:
        parts.append(('class:transcript.tool.sep', sep))
        first, sep, extras = extras.partition(' · ')
        parts.append(('class:transcript.tool.fail' if mark == '✗' and len(parts) < 9 else
                      'class:transcript.step.clean' if first == 'без ошибок' else
                      'class:transcript.step.warn' if re.fullmatch(r'\d+ ошиб\S*', first) else 'class:transcript.tool', first))
    return parts


DIFF_MORE = '▸ ещё '         # the folded change panel's last line: a click unfolds it
DIFF_LESS = '▴ свернуть'     # ... and the unfolded one's last line folds it back
DIFF_FULL = 400              # lines of an unfolded panel (the rest: /diff)


def think_fragments(line):
    """The «Думаю» button: a plaque, then what a click does."""
    body = line[len(THINK):]
    head, sep, rest = body.partition('  ')
    return [('', '  '), ('class:think.button', line[2:len(THINK)] + head), ('class:think.hint', sep + rest)]


def diff_fragments(line):
    """A line of the change panel: a faint box, the number column, added and removed lines tinted."""
    body = line[len(DIFF):]
    mark = body[:1]
    head, bar, text = body[1:].partition(' │ ')
    tint = {'+': 'add', '−': 'del'}.get(mark, 'ctx')
    if not bar:
        return [('class:transcript.tool.mark', DIFF[:4]), ('class:diff.panel.edge', DIFF[4:]),
                ('class:diff.panel.ctx', body)]
    return [('class:transcript.tool.mark', DIFF[:4]), ('class:diff.panel.edge', DIFF[4:]),
            ('class:diff.panel.' + tint + '.mark', mark), ('class:diff.panel.num', head + bar),
            ('class:diff.panel.' + tint, text)]


def hint_fragments(line):
    """'hint: Enter отправить · F2 тема': a quiet label, each key bright, its words dim."""
    parts = [('class:transcript.hint.label', HINT.rstrip()), ('', ' ')]
    for number, piece in enumerate(line[len(HINT):].split(' · ')):
        if number:
            parts.append(('class:transcript.hint.sep', ' · '))
        key, space, words = piece.partition(' ')
        parts += [('class:transcript.hint.key', key), ('class:transcript.hint', space + words)]
    return parts


def analyze(lines, notes=()):
    """Per logical line: (block, code). block: user | agent | card | note (no rail); code: '' | fence | code.

    `notes`: numbers of lines where an interface notice starts (TUIState.note_lines); a notice printed
    after an answer is not part of that answer."""
    result, block, inside = [], 'note', False
    for number, line in enumerate(lines):
        if (number in notes or line.startswith(HINT)) and not line.startswith((USER, AGENT, CARD)):
            block, inside = 'note', False
        elif line.startswith(USER):
            block, inside = 'user', False
        elif line.startswith(AGENT):
            block, inside = 'agent', False
        elif line.startswith(CARD):
            block = 'card'
        elif line.startswith(SYSTEM_MARKS) and not inside:
            block = 'note'
        elif block == 'user' and not line.startswith('     '):
            block = 'note'      # the gap between your message and the answer
        elif block == 'card' and not line:
            block = 'note'      # a card ends at its blank line
        fence = line.lstrip().startswith('```')
        result.append((block, 'fence' if fence else ('code' if inside else '')))
        if fence:
            inside = not inside
    # Blank lines that end a block before the next message (or the end) carry no rail: the gap is a gap.
    following_head = True
    for number in range(len(lines) - 1, -1, -1):
        line = lines[number]
        if not line.strip():
            if following_head and result[number][1] == '':
                result[number] = ('note', '')
        else:
            following_head = line.startswith((USER, AGENT, CARD, HINT) + SYSTEM_MARKS) or number in notes
    return result


class TranscriptLexer(Lexer):
    def __init__(self, notes=None, ui=None):
        self._key = None
        self._info = []
        self.notes = notes          # callable -> frozenset of line numbers where notices start
        self.ui = ui                # callable -> frozenset of line numbers drawn by the interface (steps, thoughts)

    def info(self, lines):
        notes = self.notes() if callable(self.notes) else frozenset()
        key = (len(lines), hash(tuple(lines[-48:])), hash(tuple(lines[:48])), hash(notes))
        if key != self._key:
            self._info, self._key = analyze(lines, notes), key
            langs, lang, opened = {}, '', False
            for number, (block, code) in enumerate(self._info):
                if code == 'fence':
                    opened = not opened
                    lang = lines[number].lstrip()[3:].strip() if opened else ''
                elif code == 'code':
                    langs[number] = lang
            self._langs = langs
            # A code block is drawn as one even panel: every line of it, the fences too, is padded to the widest
            # (capped) — not a ragged edge where each line's background ends with its text.
            widths, start = {}, None
            for number, (block, code) in enumerate(self._info):
                if code == 'fence' and start is None:
                    start = number
                elif code == 'fence':
                    wide = min(CODE_WIDTH, max(cells_of(lines[n]) for n in range(start, number + 1)) + 2)
                    for n in range(start, number + 1):
                        widths[n] = wide
                    start = None
            self._widths = widths
        return self._info

    def lex_document(self, document):
        lines = document.lines
        info = self.info(lines)

        def get_line(number):
            if number >= len(lines):
                return []
            line = lines[number]
            block, code = info[number] if number < len(info) else ('note', '')
            if code == 'fence':
                stripped = line.lstrip()
                return _pad([('', line[:len(line) - len(stripped)]), ('class:transcript.fence', '───'),
                             ('class:transcript.fence.lang', stripped[3:])], getattr(self, '_widths', {}).get(number), line)
            if code == 'code':
                return _pad(code_fragments(line, getattr(self, '_langs', {}).get(number, '')),
                            getattr(self, '_widths', {}).get(number), line)
            drawn = not callable(self.ui) or number in self.ui()     # not an answer line that only looks like a step
            if line.startswith(THINK) and drawn:
                return think_fragments(line)
            if line.startswith(THOUGHT) and drawn:
                return [('class:think.rail', THOUGHT), ('class:think.text', line[len(THOUGHT):])]
            if line.startswith(DIFF):
                return diff_fragments(line)
            if line.startswith(USER):
                return [('class:transcript.user.label', USER), ('class:transcript.user', line[len(USER):])]
            if block == 'user':
                return [('class:transcript.user', line)]
            if line.startswith(HINT) and block == 'note':
                return hint_fragments(line)
            if line.startswith(AGENT):
                return [('class:transcript.agent.label', AGENT)] + markdown(line[len(AGENT):])
            if line.startswith(TOOL) or (line.startswith(STEP) and drawn):
                return tool_fragments(line)
            if line.startswith(CARD):
                return [('class:transcript.card', line)]
            if line.startswith(SYSTEM_MARKS) and block == 'note':
                return [('class:transcript.system.mark', line[:2]), ('class:transcript.system', line[2:])]
            for label in LABELS:
                if line.startswith(label):
                    return [('class:transcript.label', label), ('', line[len(label):])]
            if block == 'note':
                after = lines[number + 1] if number + 1 < len(lines) else ''
                notes = self.notes() if callable(self.notes) else ()
                if number in notes and after.strip() and not line.startswith(' ') and not after.startswith(HINT):
                    return [('class:transcript.note.title', line)]        # the first line of a longer notice
                before = lines[number - 1] if number else ''
                if (not before.strip() and after.startswith('  ') and after.strip() and line.strip()
                        and not line.startswith(' ') and cells_of(line) <= 60):
                    return [('class:transcript.note.subtitle', line)]     # a section inside it (/help, /memory)
                return [('class:transcript.note', line)]
            return markdown(line)
        return get_line

    def rail(self, lines, number):
        """Two cells drawn before every visual line of logical line `number`."""
        info = self.info(lines)
        if number >= len(info):
            return [('', '  ')]
        block = info[number][0]
        if block == 'user':
            return [('class:transcript.rail.user', '▌ ')]     # your turn: a solid accent bar, like a quoted prompt
        if block == 'card':
            return [('class:transcript.rail.card', '┃ ')]
        if block == 'agent':
            line = lines[number] if number < len(lines) else ''
            if line.startswith(AGENT):
                return [('class:transcript.rail.agent.head', '● ')]     # where an answer starts; its body stays clean
            return [('', '  ')]
        return [('', '  ')]


class DiffLexer(Lexer):
    """Approval text: '+ ' and '- ' lines of the change preview stand out; everything else is plain."""

    def lex_document(self, document):
        lines = document.lines

        def get_line(number):
            line = lines[number] if number < len(lines) else ''
            if line.startswith('+ '):
                return [('class:diff.add', line)]
            if line.startswith('- '):
                return [('class:diff.del', line)]
            if line.startswith('─ ') or line.startswith('ПЕРЕЗАПИСАТЬ'):
                return [('class:diff.head', line)]
            if line.startswith(HINT):
                return hint_fragments(line)
            return [('', line)]
        return get_line


class BoldFilter:
    """Streamed answer text without the «**» of bold: the markers would take cells on screen and leave gaps
    («потом   главный модуль   app.py»). Text inside ``` blocks and `inline code` keeps every character.
    The model's history and «копировать ответ» keep the original text; only the dialogue view changes."""

    def __init__(self):
        self.pending = ''
        self.fence = False
        self.inline = False

    def feed(self, text, final=False):
        text = self.pending + text
        self.pending = ''
        if not final:
            hold = len(text) - len(text.rstrip('*`'))      # a marker may continue in the next piece
            if hold:
                text, self.pending = text[:-hold], text[-hold:]
        out, index = [], 0
        while index < len(text):
            if text.startswith('```', index):
                self.fence = not self.fence
                out.append('```')
                index += 3
                continue
            char = text[index]
            if char == '\n':
                self.inline = False
            elif char == '`' and not self.fence:
                self.inline = not self.inline
            elif char == '*' and not self.fence and not self.inline and text.startswith('**', index):
                index += 2
                continue
            out.append(char)
            index += 1
        return ''.join(out)

    def flush(self):
        return self.feed('', final=True) if self.pending else ''


def strip_bold(text):
    """The same for a whole stored answer (history replay)."""
    return BoldFilter().feed(text, final=True)
