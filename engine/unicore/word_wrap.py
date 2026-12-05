"""Wrapping at word boundaries for the full-screen interface (display only).

prompt_toolkit wraps a long line at the last cell that fits, even in the middle of a word. Here a line is
broken at spaces; a token longer than a whole row is broken after '/', '-' and similar or before a '.',
and only a token with no such place is cut by cells. Continuation rows keep the hanging indent of tool
steps, list items and your messages.

The text itself never changes: in an editable or selectable buffer the processor only inserts padding
cells (mapped back to the source positions), so selection, copy and the cursor see the original
characters. Read-only labels are split into rows at the width they are drawn with.
"""
import re

from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, UIContent
from prompt_toolkit.layout.processors import Processor, Transformation
from prompt_toolkit.layout.utils import explode_text_fragments
from prompt_toolkit.utils import get_cwidth
from .safe_cwidth import install as _install_safe_cwidth
_install_safe_cwidth()   # width via the stdlib, not wcwidth's native part (its C code crashed on Windows)

# A hanging indent: tool steps, bullets and numbered items, notices with a sign, your message.
# Also a two-column line ('  /quit /exit     Выйти…' in /help): continuation rows start under the description.
_HANG = re.compile(r'[ \t]+[^ \t]+(?: [^ \t]+)?[ \t]{2,}(?=\S)|[ \t]*(?:▸ |[-*•·] |\d{1,3}[.)] |[◆✓✗◐✻┆⚠●▍│›] |Вы › )?')
_AFTER = set('/\\-–—,;:&?=+|')       # inside an overlong token a row may end after these
_GLUE = {'·', '—', '–', '-', '|', '→', '›', ':', '»'}   # a lone separator stays on the row of the word before it
_BINDS_NEXT = {'—', '–', '→', '«'}                      # ... and these also keep the word after them ('/help — команды')
MIN_WIDTH = 8


def hang(text):
    match = _HANG.match(text)
    return get_cwidth(match.group(0).replace('\t', ' ')) if match else 0


def _chunks(chars, start, end):
    """Pieces of an overlong token: each ends after a separator or before a '.'."""
    pieces, begin = [], start
    for index in range(start, end):
        char = chars[index]
        if char == '.' and index > begin and chars[index - 1] != '.':
            pieces.append((begin, index))
            begin = index
        if char in _AFTER:
            pieces.append((begin, index + 1))
            begin = index + 1
    if begin < end:
        pieces.append((begin, end))
    return pieces


def plan(chars, widths, width, indent=0):
    """Where rows start: a list of (index, hidden) where a new row begins at chars[index] and the `hidden`
    spaces just before it are not drawn (they are the break). Rows after the first start at `indent`."""
    count = len(chars)
    if width < MIN_WIDTH or sum(widths) <= width:
        return []
    indent = indent if indent <= width // 3 else 0
    rows, column, index = [], 0, 0
    places = []          # break places on the current row: (index, hidden, column there, allowed)
    previous = ''        # the word before the current space run

    def run(start, test):
        end = start
        while end < count and test(chars[end]):
            end += 1
        return end

    def cells(start, end):
        return sum(widths[start:end])

    def new_row(start, hidden):
        rows.append((start, hidden))
        places.clear()

    def hard(start, end, column):
        for position in range(start, end):
            if column + widths[position] > width and column > indent:
                new_row(position, 0)
                column = indent
            column += widths[position]
        return column

    while index < count:
        if chars[index] == ' ':
            end = run(index, lambda c: c == ' ')
            size = cells(index, end)
            word_end = run(end, lambda c: c != ' ')
            word = cells(end, word_end)
            allowed = previous not in _BINDS_NEXT and ''.join(chars[end:word_end]) not in _GLUE
            if index == 0 or end == count or word == 0:
                column = hard(index, end, column)             # indentation, trailing spaces
            elif column + size + word <= width:
                places.append((end, end - index, column + size, allowed))
                column += size
            else:
                first = _chunks(chars, end, word_end)[0]
                back = next((place for place in reversed(places) if place[3]), None) if not allowed else None
                if word > width - indent and column + size + cells(*first) <= width:
                    column += size                            # an overlong token starts on this row
                elif back is not None and indent + column - back[2] + size + word <= width:
                    moved = column - back[2] + size           # 'команды ·' or '/help —' moves down together
                    new_row(back[0], back[1])
                    column = indent + moved
                else:
                    new_row(end, end - index)
                    column = indent
            index = end
            continue
        end = run(index, lambda c: c != ' ')
        size = cells(index, end)
        previous = ''.join(chars[index:end])
        if column + size <= width:
            column += size
        elif size <= width - indent and column > indent:
            new_row(index, 0)
            column = indent + size
        else:
            places.clear()
            for start, stop in _chunks(chars, index, end):
                piece = cells(start, stop)
                if column + piece <= width:
                    column += piece
                elif piece <= width - indent and column > indent:
                    new_row(start, 0)
                    column = indent + piece
                else:
                    column = hard(start, stop, column)
        index = end
    return rows


def _exploded(fragments):
    exploded = explode_text_fragments(fragments)
    if any('[ZeroWidthEscape]' in item[0] for item in exploded):
        return None
    return exploded


class WordWrapProcessor(Processor):
    """For a BufferControl in a window with wrap_lines: pads rows so the window's own wrap falls between
    words. `prefix` is the width of the window's line prefix (the dialogue rail)."""

    def __init__(self, prefix=0):
        self.prefix = prefix

    def apply_transformation(self, transformation_input):
        fragments = transformation_input.fragments
        width = transformation_input.width - self.prefix
        from .terminal_ui import cells
        if cells(''.join(item[1] for item in fragments)) <= width:
            return Transformation(fragments)          # fits: nothing to move (most lines; the frame rate, 2.12)
        exploded = _exploded(fragments)
        if exploded is None or width < MIN_WIDTH:
            return Transformation(fragments)
        chars = [item[1] for item in exploded]
        widths = [get_cwidth(char) for char in chars]
        indent = hang(''.join(chars))
        rows = plan(chars, widths, width, indent)
        if not rows:
            return Transformation(fragments)
        indent = indent if indent <= width // 3 else 0
        starts = dict(rows)
        hidden = set()
        for start, skip in rows:
            hidden.update(range(start - skip, start))
        out, to_display, to_source, column = [], [], [], 0
        for position, item in enumerate(exploded):
            if position in starts:
                style = exploded[position - 1][0] if position else item[0]
                anchor = position - starts[position]
                out += [(style, ' ')] * (width - column) + [(style, ' ')] * indent
                to_source += [anchor] * (width - column) + [position] * indent
                column = indent
            to_display.append(len(out))
            if position in hidden:
                continue
            out.append(item[:2] if len(item) > 2 else item)
            to_source.append(position)
            column += widths[position]
        total, shown = len(exploded), len(out)

        def source_to_display(index):
            return to_display[index] if 0 <= index < total else shown + max(0, index - total)

        def display_to_source(index):
            return to_source[index] if 0 <= index < shown else total + max(0, index - shown)
        return Transformation(out, source_to_display, display_to_source)


def wrap_fragment_line(fragments, width):
    """One line of formatted text as a list of rows (display only)."""
    exploded = _exploded(fragments)
    if exploded is None or width < MIN_WIDTH:
        return [fragments]
    chars = [item[1] for item in exploded]
    widths = [get_cwidth(char) for char in chars]
    indent = hang(''.join(chars))
    rows = plan(chars, widths, width, indent)
    if not rows:
        return [fragments]
    indent = indent if indent <= width // 3 else 0
    result, begin = [], 0
    for start, skip in rows:
        result.append(list(exploded[begin:start - skip]))
        begin = start
    result.append(list(exploded[begin:]))
    pad = [(exploded[0][0], ' ' * indent)] if indent else []
    return [result[0]] + [pad + row for row in result[1:]]


def _wrap_label(control):
    if getattr(control, '_word_wrap', False):
        return
    original = control.create_content

    def create_content(width, height):
        content = original(width, height)
        if width is None or width < MIN_WIDTH or getattr(content, 'line_count', 0) > 2000:
            return content
        lines = [content.get_line(number) for number in range(content.line_count)]
        if any(len(item) > 2 for line in lines for item in line):
            return content                  # clickable text: rows must stay the control's own lines
        rows = []
        for line in lines:
            rows += wrap_fragment_line(line, width)
        if len(rows) == content.line_count:
            return content
        return UIContent(get_line=lambda number: rows[number] if 0 <= number < len(rows) else [],
                         line_count=len(rows), show_cursor=False)
    control.create_content = create_content
    control._word_wrap = True


def word_wrap(container, prefix=0):
    """Word wrapping for every wrapping text window inside `container` (a widget or a container): buffers
    get the processor, read-only labels are split into rows. Focusable formatted text is left alone."""
    from prompt_toolkit.layout import Window
    from prompt_toolkit.layout.layout import walk
    root = container.__pt_container__() if hasattr(container, '__pt_container__') else container
    for item in walk(root, skip_hidden=False):
        if not isinstance(item, Window):
            continue
        try:
            wraps = item.wrap_lines()
        except Exception:  # noqa: BLE001
            wraps = False
        if not wraps:
            continue
        control = item.content
        if isinstance(control, BufferControl):
            processors = control.input_processors
            if processors is None:
                control.input_processors = processors = []
            if not any(isinstance(processor, WordWrapProcessor) for processor in processors):
                processors.append(WordWrapProcessor(prefix))
        elif isinstance(control, FormattedTextControl) and not control.is_focusable():
            _wrap_label(control)
    return container
