"""Pipe tables of an answer, padded into straight columns once the answer is complete.

Only spaces inside the cells change: the copied answer is still the same Markdown table. A table wider than
the dialogue, or one with an uneven number of cells, is left as the model wrote it.
"""
import re

from .terminal_ui import cells

RULE = re.compile(r'^\s*:?-+:?\s*$')


def _row(line):
    body = line.strip()
    if not (body.startswith('|') and body.endswith('|') and len(body) > 1):
        return None
    return [cell.strip() for cell in body[1:-1].split('|')]


def _format(rows, aligns):
    widths = [max(3, max(cells(row[i]) for row in rows if not RULE.match(row[i] or '-'))) for i in range(len(rows[0]))]
    out = []
    for row in rows:
        if all(RULE.match(cell) for cell in row):
            parts = []
            for width, align in zip(widths, aligns):
                left, right = align
                parts.append((':' if left else '-') + '-' * width + (':' if right else '-'))
            out.append('|' + '|'.join(parts) + '|')
        else:
            parts = []
            for cell, width, align in zip(row, widths, aligns):
                pad = width - cells(cell)
                parts.append(' ' + (' ' * pad + cell if align == (False, True) else cell + ' ' * pad) + ' ')
            out.append('|' + '|'.join(parts) + '|')
    return out


def align(text, width):
    """`text` with every well-formed pipe table padded to straight columns (if it fits in `width` cells)."""
    lines = text.split('\n')
    result, index, fenced = [], 0, False
    while index < len(lines):
        if lines[index].lstrip().startswith('```'):
            fenced = not fenced
        if fenced or lines[index].lstrip().startswith('```'):
            result.append(lines[index])
            index += 1
            continue
        rows, end = [], index
        while end < len(lines) and _row(lines[end]) is not None:
            rows.append(_row(lines[end]))
            end += 1
        usable = (len(rows) >= 2 and len({len(row) for row in rows}) == 1 and all(RULE.match(cell) for cell in rows[1]))
        if usable:
            aligns = [(cell.startswith(':'), cell.endswith(':')) for cell in rows[1]]
            formatted = _format(rows, aligns)
            if max(cells(line) for line in formatted) <= width:
                result += formatted
                index = end
                continue
        if end > index:
            result += lines[index:end]
            index = end
        else:
            result.append(lines[index])
            index += 1
    return '\n'.join(result)


def align_last_answer(tui):
    """Pad the tables of the answer that just ended (the dialogue text after the last «[unicore] › »)."""
    from .transcript_style import AGENT
    state = tui.state
    text = state.transcript
    start = text.rfind(AGENT)
    if start < 0 or '|' not in text[start:]:
        return False
    if any(offset > start for offset in getattr(state, '_notes', [])):
        return False                      # a notice was printed inside: leave the text where it is
    info = tui.dialogue.window.render_info if hasattr(tui, 'dialogue') else None
    width = (info.window_width if info is not None else 78) - 2
    tail = align(text[start:], width)
    if tail == text[start:]:
        return False
    rewrite = getattr(state, 'rewrite_tail', None)
    if callable(rewrite):
        return rewrite(start, tail)          # the marks of step lines keep their lines
    state._transcript = text[:start] + tail
    state._note_cache = None
    return True
