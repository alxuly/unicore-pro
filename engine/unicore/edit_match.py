"""Where an edit goes: exact first, then a careful tolerant match, and errors that help the model recover (3.12).

Weaker and local models often copy old_text almost right: trailing spaces lost, a tab turned into spaces, the
indentation of a block dropped or doubled. An edit that fails sends the model back for another read and another try
(the bench counts these as «правки мимо текста»). Here:

- exact: old_text occurs once — as before, always first;
- trailing whitespace: the same lines once the line ends are ignored;
- indentation: the same lines once the leading whitespace is ignored, and every non-blank line is off by the same
  indentation — new_text is then re-indented by that same amount, so the code keeps its structure.

A tolerant match is used only when it is UNIQUE in the file; otherwise nothing is changed. The result says how the
text was matched, so the model sees it. Failing edits explain themselves: the closest block of the file with line
numbers (no_match) or the lines of every occurrence (non_unique_match).

UNICORE_EDIT_STRICT=1 turns the tolerant match off (exact only, as before 3.12) — for an A/B run of the bench.
"""
import difflib
import os

NEAREST_SCAN_LINES = 20000     # a bigger file gets no «closest text» hint (the search would take too long)
SNIPPET_LINES = 12


class Match:
    __slots__ = ('start', 'end', 'how', 'shift')

    def __init__(self, start, end, how, shift=None):
        self.start, self.end, self.how, self.shift = start, end, how, shift


def _indent(line):
    return line[:len(line) - len(line.lstrip(' \t'))]


def _lines(text):
    """[(start offset, line without its end, line end)]."""
    out, position = [], 0
    for raw in text.splitlines(keepends=True):
        body = raw.rstrip('\r\n')
        out.append((position, body, raw[len(body):]))
        position += len(raw)
    return out


def _windows(file_lines, wanted, same):
    hits = []
    count = len(wanted)
    for index in range(len(file_lines) - count + 1):
        if all(same(file_lines[index + offset][1], wanted[offset]) for offset in range(count)):
            hits.append(index)
            if len(hits) > 1:
                break
    return hits


def _shift(file_lines, index, wanted):
    """The single indentation change between old_text and the file: ('add', prefix) / ('remove', prefix), or None
    when the lines disagree (then the match is refused)."""
    changes = set()
    for offset, line in enumerate(wanted):
        if not line.strip():
            continue
        have, given = _indent(file_lines[index + offset][1]), _indent(line)
        if have == given:
            changes.add(('add', ''))
        elif have.endswith(given):
            changes.add(('add', have[:len(have) - len(given)]))
        elif given.endswith(have):
            changes.add(('remove', given[:len(given) - len(have)]))
        else:
            return None
    return changes.pop() if len(changes) == 1 else None


def locate(text, old):
    """A Match for the one place `old` belongs in `text`, or None (absent or ambiguous). Exact text comes first."""
    count = text.count(old)
    if count == 1:
        start = text.index(old)
        return Match(start, start + len(old), 'exact')
    if count > 1 or not old.strip() or os.environ.get('UNICORE_EDIT_STRICT') == '1':
        return None
    file_lines = _lines(text)
    wanted = old.split('\n')
    keeps_end = old.endswith('\n')
    if keeps_end:
        wanted = wanted[:-1]
    wanted = [line.rstrip('\r') for line in wanted]
    if not wanted or len(wanted) > len(file_lines):
        return None
    for how, same in (('trailing whitespace', lambda have, given: have.rstrip() == given.rstrip()),
                      ('indentation', lambda have, given: have.strip() == given.strip())):
        hits = _windows(file_lines, wanted, same)
        if len(hits) != 1:
            if len(hits) > 1:
                return None          # ambiguous even when tolerant: never guess
            continue
        index = hits[0]
        shift = None
        if how == 'indentation':
            shift = _shift(file_lines, index, wanted)
            if shift is None:
                return None
        last = file_lines[index + len(wanted) - 1]
        start = file_lines[index][0]
        end = last[0] + len(last[1]) + (len(last[2]) if keeps_end else 0)
        return Match(start, end, how, shift)
    return None


def adapt(new, match):
    """new_text as it must be written at a tolerant match (re-indented like the file)."""
    if match.shift is None or not match.shift[1]:
        return new
    kind, prefix = match.shift
    out = []
    for line in new.split('\n'):
        if not line.strip():
            out.append(line)
        elif kind == 'add':
            out.append(prefix + line)
        else:
            out.append(line[len(prefix):] if line.startswith(prefix) else line)
    return '\n'.join(out)


def replace(text, old, new):
    """(new text, how) for one edit, or (None, None) when there is no single place for it."""
    match = locate(text, old)
    if match is None:
        return None, None
    return text[:match.start] + adapt(new, match) + text[match.end:], match.how


# ------------------------------------------------------------------ errors that help

def occurrences(text, old, limit=8):
    """1-based line numbers of the first exact occurrences."""
    lines, position = [], text.find(old)
    while position >= 0 and len(lines) < limit:
        lines.append(text.count('\n', 0, position) + 1)
        position = text.find(old, position + 1)
    return lines


def nearest(text, old):
    """(line number, similarity 0..1, numbered snippet) of the block most like `old`, or None."""
    file_lines = text.splitlines()
    wanted = old.strip('\n').splitlines()
    if not wanted or not file_lines or len(file_lines) > NEAREST_SCAN_LINES:
        return None
    size = len(wanted)
    target = '\n'.join(line.strip() for line in wanted)
    anchors = [line.strip() for line in wanted if line.strip()]
    first = anchors[0] if anchors else ''
    best = None
    # cheap pass: windows whose first line resembles any line of old_text; then the full comparison
    candidates = []
    for index, line in enumerate(file_lines):
        stripped = line.strip()
        if not stripped:
            continue
        quick = difflib.SequenceMatcher(None, stripped, first, autojunk=False).quick_ratio() if first else 0
        if quick >= 0.6:
            candidates.append(max(0, index - (size - 1)) if quick < 0.8 else index)
            candidates.append(index)
    for index in sorted(set(candidates))[:4000]:
        window = '\n'.join(line.strip() for line in file_lines[index:index + size])
        ratio = difflib.SequenceMatcher(None, window, target, autojunk=False).ratio()
        if best is None or ratio > best[1]:
            best = (index, ratio)
    if best is None or best[1] < 0.5:
        return None
    index = best[0]
    shown = file_lines[index:index + min(size, SNIPPET_LINES)]
    snippet = '\n'.join('%6d\t%s' % (index + 1 + offset, line) for offset, line in enumerate(shown))
    return index + 1, best[1], snippet


def no_match_message(text, old, prefix=''):
    hint = nearest(text, old)
    message = prefix + 'old_text does not occur in the file; nothing was changed.'
    if hint is not None:
        line, ratio, snippet = hint
        message += (' The closest text is at line %d (%d%% similar) — copy old_text verbatim from it '
                    '(line numbers and the tab after them are not part of the file):\n%s' % (line, round(ratio * 100), snippet))
    else:
        message += ' Read the file again (read_file) and copy old_text verbatim.'
    return message


def non_unique_message(text, old, count, prefix=''):
    lines = occurrences(text, old)
    return (prefix + 'old_text must occur exactly once (found %d, at lines %s%s); nothing was changed. Add a neighbouring '
            'line that is unique (for example the def/class line above) to old_text, or set replace_all=true to change '
            'every occurrence.' % (count, ', '.join(map(str, lines)), ', …' if count > len(lines) else ''))
