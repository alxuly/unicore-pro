"""Two things that keep the dialogue readable while the agent works.

1. Live command output. While run_command is going, the last lines of its output appear under the step, with the
   time it has been running («◐ Команда  pytest -q · идёт 12 с» + «┊ tests/test_x.py ....F.»). When it ends the
   lines go away and the step shows its result as before. The executor feeds LiveTail from the capture threads
   (tools.py); the interface redraws from its ticker twice a second.
2. Small steps fold. Three or more reads, file lists and searches in a row become one line
   «✓ Изучение  прочитано 4 файла, список файлов · 5 шагов  ▸ развернуть»; a click unfolds them.
"""
import re
import threading
import time

TAIL_BYTES = 8192
TAIL_LINES = 3
QUIET = ('Чтение', 'Список файлов', 'Поиск', 'Прошлые сессии', 'История')
FOLD_AT = 3
UNFOLD = '▸ развернуть'
_ANSI = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]')
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')


class LiveTail:
    """The last few kilobytes a running command printed (stdout and stderr together). Thread-safe."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data = b''
        self.version = 0
        self.active = False

    def start(self):
        with self._lock:
            self._data, self.active = b'', True
            self.version += 1

    def feed(self, chunk):
        if not chunk:
            return
        with self._lock:
            self._data = (self._data + chunk)[-TAIL_BYTES:]
            self.version += 1

    def stop(self):
        with self._lock:
            self.active = False
            self.version += 1

    def lines(self, count=TAIL_LINES, width=100):
        with self._lock:
            data = self._data
        rows = output_rows(data.decode('utf-8', errors='replace'))
        return [line if width is None or len(line) <= width else line[:width - 1] + '…' for line in rows[-count:]]

    def total(self):
        with self._lock:
            data = self._data
        return len(output_rows(data.decode('utf-8', errors='replace')))


def output_rows(text):
    """A command's output as lines for the dialogue: colours and control characters gone, a progress bar's last
    state only, empty lines dropped."""
    rows = []
    for raw in str(text or '').split('\n'):
        raw = raw.rstrip('\r').split('\r')[-1]
        line = _CONTROL.sub(' ', _ANSI.sub('', raw)).rstrip().expandtabs(4)
        if line.strip():
            rows.append(line)
    return rows


OPEN_LINES = 40                 # a running command's output, unfolded (a click on it or «Развернуть»)
TO_BACKGROUND = '  ↓ клик — в фон'
MORE_LIVE = '▸ весь вывод'
LESS_LIVE = '▴ свернуть вывод'


def tick(tui):
    """Redraw the running command's step with its time and output tail (UI thread, from the ticker)."""
    live = tui.__dict__.get('_live_step')
    if not live:
        return False
    intents = tui.__dict__.get('_intents', {})
    entry = intents.get(live['id'])
    if entry is None or len(entry) < 6 or not entry[2]:
        tui._live_step = None
        return False
    from .transcript_style import DIFF, seconds_text, step_line
    if getattr(tui, 'pending', None) is not None:
        return False                         # still waiting for the person's answer: the command has not started
    waited = entry[6] if len(entry) >= 7 else getattr(tui, '_approval_waited', 0.0)
    elapsed = time.monotonic() - entry[4] - max(0.0, getattr(tui, '_approval_waited', 0.0) - waited)
    if elapsed < 1.0:
        return False
    try:
        columns = tui.app.output.get_size().columns
    except Exception:  # noqa: BLE001 - no screen yet
        columns = 100
    tail = live['tail']
    opened = live.get('open', bool(tui.__dict__.get('_expanded')))
    width = max(20, columns - 16)
    rows = (tail.lines(OPEN_LINES if opened else TAIL_LINES, None if opened else width) if tail is not None else [])
    total = tail.total() if tail is not None else 0
    head = step_line('◐', entry[2], ' · идёт ' + seconds_text(elapsed))
    can_detach = getattr(getattr(tui, '_core_tools', lambda: None)(), 'background', None) is not None
    text = head + (TO_BACKGROUND if can_detach else '') + ''.join('\n' + DIFF + ' ' + row for row in rows)
    if opened:
        text += '\n' + DIFF + '  ' + LESS_LIVE
    elif total > len(rows):
        text += '\n' + DIFF + '  ' + MORE_LIVE + ' · ' + str(total) + ' ' + _plural(total, ('строка', 'строки', 'строк'))
    if text == entry[3]:
        return False
    if tui.state.replace_last(entry[3], text, ui=True):
        intents[live['id']] = entry[:3] + (text,) + entry[4:]
        return True
    tui._live_step = None
    return False


def live_click(tui, number):
    """A click inside the running command's step: on its first line — to the background; on its output —
    unfold or fold the output. False when the line is not the running command's."""
    live = tui.__dict__.get('_live_step')
    if not live:
        return False
    entry = tui.__dict__.get('_intents', {}).get(live['id'])
    if entry is None or len(entry) < 4 or not entry[3]:
        return False
    transcript = tui.state.transcript
    at = transcript.rfind(entry[3])
    if at < 0:
        return False
    first = transcript.count('\n', 0, at)
    last = first + entry[3].count('\n')
    if not first <= number <= last:
        return False
    if number == first:
        return to_background(tui)
    live['open'] = not live.get('open', bool(tui.__dict__.get('_expanded')))
    tick(tui)
    refresh = getattr(tui, '_refresh_transcript', None)
    if callable(refresh):
        refresh()
    return True


def to_background(tui):
    """The running command goes on in the background; the agent gets its job id and carries on."""
    core = tui._core_tools() if callable(getattr(tui, '_core_tools', None)) else None
    jobs = getattr(core, 'background', None)
    if core is None or jobs is None:
        tui.notice('Фоновые команды недоступны в этом режиме: команда продолжает идти здесь.')
        return True
    if len(jobs.running()) >= 4:
        tui.notice('В фоне уже 4 команды: остановите одну (клик по ней под полем ввода), потом переносите эту.')
        return True
    core.detach_event.set()
    tui._toast('Команда уходит в фон: она под полем ввода, клик — вывод и «Остановить»', 4)
    return True


def began(tui, ident, name):
    """A step started: watch it when it is a foreground command."""
    if name != 'run_command':
        return
    core = tui._core_tools() if callable(getattr(tui, '_core_tools', None)) else None
    tui._live_step = {'id': ident, 'tail': getattr(core, 'live_output', None)}


def ended(tui, ident):
    live = tui.__dict__.get('_live_step')
    if live and live['id'] == ident:
        tui._live_step = None


# --------------------------------------------------------------------------------------------- folding

def _verb(line):
    from .transcript_style import STEP_PAD
    return line[4:4 + STEP_PAD].strip() if line.startswith('  ✓ ') else ''


def _plural(number, forms):
    if number % 10 == 1 and number % 100 != 11:
        return forms[0]
    if number % 10 in (2, 3, 4) and number % 100 not in (12, 13, 14):
        return forms[1]
    return forms[2]


def summary(lines):
    from .transcript_style import step_line
    counts = {}
    for line in lines:
        verb = _verb(line)
        counts[verb] = counts.get(verb, 0) + 1
    parts = []
    reads = counts.pop('Чтение', 0)
    if reads:
        parts.append('прочитано %d %s' % (reads, _plural(reads, ('файл', 'файла', 'файлов'))))
    lists = counts.pop('Список файлов', 0)
    if lists:
        parts.append('список файлов' if lists == 1 else 'списков файлов: %d' % lists)
    searches = counts.pop('Поиск', 0)
    if searches:
        parts.append('поиск' if searches == 1 else 'поисков: %d' % searches)
    for verb, number in counts.items():
        parts.append(verb.lower() + ('' if number == 1 else ': %d' % number))
    total = len(lines)
    return step_line('✓', 'Изучение · ' + ', '.join(parts),
                     ' · %d %s  %s' % (total, _plural(total, ('шаг', 'шага', 'шагов')), UNFOLD))


def finished(tui, final, ok):
    """A step's final line is in the dialogue: fold a run of small steps. Never raises."""
    try:
        run = tui.__dict__.get('_quiet_run')
        if not ok or not final or _verb(final) not in QUIET:
            tui._quiet_run = None
            return
        transcript = tui.state.transcript
        if run is not None and transcript.endswith(run['shown'] + final + '\n'):
            run['lines'].append(final)
            old = run['shown'] + final + '\n'
        else:
            if not transcript.endswith(final + '\n'):
                tui._quiet_run = None
                return
            run = tui._quiet_run = {'lines': [final], 'shown': '', 'open': bool(tui.__dict__.get('_expanded'))}     # «Развернуть»: stay open
            old = final + '\n'
        if run['open'] or len(run['lines']) < FOLD_AT:
            run['shown'] = old
            if run['open'] and len(run['lines']) >= FOLD_AT:      # open by «Развернуть»: «Свернуть» can still fold it
                groups = tui.__dict__.setdefault('_step_groups', [])
                if not groups or groups[-1] is not run:
                    groups.append(run)
                del groups[:-60]
            return
        new = summary(run['lines']) + '\n'
        if tui.state.replace_last(old, new, ui=True, at=len(transcript) - len(old)):
            run['shown'] = new
            groups = tui.__dict__.setdefault('_step_groups', [])
            if not groups or groups[-1] is not run:
                groups.append(run)
            del groups[:-60]
    except Exception:  # noqa: BLE001 - display only
        tui._quiet_run = None


def toggle(tui, number):
    """A click on «▸ развернуть»: the folded steps come back in their place."""
    lines = tui.dialogue.buffer.document.lines
    if '\n'.join(lines) != tui.state.transcript or not 0 <= number < len(lines) or number not in tui.state.ui_lines():
        return False
    line = lines[number]
    if not line.startswith('  ✓ ') or not line.endswith(UNFOLD):
        return False
    at = tui.state.line_offset(number)
    for run in reversed(tui.__dict__.get('_step_groups', [])):
        if run['open'] or not tui.state.transcript.startswith(run['shown'], at):
            continue
        full = ''.join(item + '\n' for item in run['lines'])
        tui.state.replace_last(run['shown'], full, ui=True, at=at)
        run['open'] = True
        run['shown'] = full
        tui._refresh_transcript()
        return True
    return False


# --------------------------------------------------------------------------------------------- after the end

PANEL_LINES = 400
END_LINES = 3          # the end of the output stays in view: that is where the result is («5 passed», the error)


def output_panel(tui, final, receipt):
    """A finished command's output under its step. Its last lines stay in view — the result is at the end
    (4.12, a friend: «после выполнения не показывает конец/результат») — and the rest folds above them as
    «▸ ещё N строк вывода»; a click (or «Развернуть») unfolds it in place (2.12: «команда просто обрезается»).
    Uses the change panels' fold (tui.toggle_diff)."""
    from .transcript_style import DIFF, DIFF_LESS
    if not final or not isinstance(receipt, dict) or receipt.get('status') == 'backgrounded':
        return False
    text = str(receipt.get('stdout') or '')
    if receipt.get('stderr'):
        text += ('\n' if text and not text.endswith('\n') else '') + str(receipt.get('stderr'))
    rows = output_rows(text)[-PANEL_LINES:]
    if not rows:
        return False
    count = len(rows)
    end = ''.join(DIFF + ' ' + row + '\n' for row in rows[-END_LINES:])
    if count <= END_LINES:                                  # all of it fits: nothing to fold
        return bool(tui.state.insert_after_line(final, end, ui=True))
    hidden = count - END_LINES
    short = end + DIFF + '  ▸ ещё ' + str(hidden) + ' ' + _plural(hidden, ('строка', 'строки', 'строк')) + ' вывода выше\n'
    full = ''.join(DIFF + ' ' + row + '\n' for row in rows) + DIFF + '  ' + DIFF_LESS + '\n'
    block = full if tui.__dict__.get('_expanded') else short
    if not tui.state.insert_after_line(final, block, ui=True):
        return False
    panels = tui.__dict__.setdefault('_diff_panels', [])
    panels.append({'short': short, 'full': full})
    del panels[:-60]
    return True
