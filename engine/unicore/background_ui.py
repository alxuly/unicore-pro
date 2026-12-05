"""What runs in the background, under the input, below the YOLO line (2.12).

One row of chips: every background command («⏵ npm run dev · 1:05», «✓ pytest · 12 с», «✗ make · код 2») and the
Workflow while its executors work («◆ Workflow · 1 из 3 готово · 0:40»). A click opens a window with what is useful:
for a command — the full command, folder, time, exit code and its last lines, with «Остановить» and «Скопировать
вывод»; for the Workflow — every executor, what it does now, and a button to open each one's steps.

Display only, except the two buttons the person presses (stop a job, copy its output). A finished command stays
for FINISHED_FOR seconds, then leaves the row (its output is still readable by the agent with command_output).
"""
import time

from .terminal_ui import cells, fit

FINISHED_FOR = 90
PEEK_LINES = 60
MARKS = {'running': '⏵', 'exited': '✓', 'failed': '✗', 'stopped': '■', 'timed_out': '✗'}


def _jobs(tui):
    manager = getattr(getattr(tui, 'terminal', None), 'jobs', None)
    if manager is None or not callable(getattr(manager, 'all', None)):
        return []
    now = time.monotonic()
    shown = []
    for job in manager.all():
        if job.status == 'running' or (job.finished is not None and now - job.finished < FINISHED_FOR):
            shown.append(job)
    return shown


def _clock(seconds):
    seconds = max(0, int(seconds))
    return '%d с' % seconds if seconds < 60 else '%d:%02d' % (seconds // 60, seconds % 60)


def _workflow(tui):
    """(head text, lanes) while the Workflow's executors are on the board, else None."""
    from . import agents_ui
    lanes = agents_ui.board(tui)
    if not lanes:
        return None
    running = sum(lane['tone'] == 'run' for _, lane in lanes)
    finished = sum(lane['tone'] in ('ok', 'done') for _, lane in lanes)
    started = min((lane.get('started') or time.monotonic()) for _, lane in lanes)
    ended = max((lane.get('ended') or time.monotonic()) for _, lane in lanes) if not running else time.monotonic()
    mark = '◆' if running else '✓'
    text = mark + ' Workflow · ' + (str(finished) + ' из ' + str(len(lanes)) + ' готово' if running else 'готово') \
        + ' · ' + _clock(ended - started)
    return text, lanes


def items(tui):
    """[(kind, value, label)] for the row."""
    out = []
    flow = _workflow(tui)
    if flow is not None:
        out.append(('workflow', None, flow[0]))
    for job in _jobs(tui):
        seconds = (job.finished or time.monotonic()) - job.started
        tail = _clock(seconds) if job.status in ('running', 'exited') else (
            'код ' + str(job.exit_code) if job.status == 'failed' else {'stopped': 'остановлена', 'timed_out': 'время вышло'}.get(job.status, job.status))
        out.append(('job', job, MARKS.get(job.status, '·') + ' ' + job.command(34) + ' · ' + tail))
    return out


def visible(tui):
    return bool(items(tui))


def height(tui):
    return 1 if visible(tui) else 0


def fragments(tui):
    try:
        width = max(20, tui.app.output.get_size().columns - 2)
    except Exception:  # noqa: BLE001 - tests, the first frame
        width = 100
    row = [('class:background.note', ' в фоне ')]
    used = cells(row[0][1])
    for kind, value, label in items(tui):
        chip = ' ' + label + ' '
        room = width - used - 2
        if room < 8:
            row.append(('class:background.note', ' …'))
            break
        chip = fit(chip, room)
        style = 'class:background.' + ('flow' if kind == 'workflow' else
                                       'run' if value.status == 'running' else
                                       'ok' if value.status == 'exited' else 'fail')
        row += [('', ' '), (style, chip, _opener(tui, kind, value))]
        used += 1 + cells(chip)
    return row


def _opener(tui, kind, value):
    def handler(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type != MouseEventType.MOUSE_UP:
            return NotImplemented
        if kind == 'workflow':
            open_workflow(tui)
        else:
            open_job(tui, value)
        return None
    return handler


# ------------------------------------------------------------------ the windows

def job_text(job):
    import os
    seconds = (job.finished or time.monotonic()) - job.started
    state = {'running': 'идёт', 'exited': 'завершилась успешно', 'failed': 'завершилась с ошибкой',
             'stopped': 'остановлена', 'timed_out': 'остановлена по времени'}.get(job.status, job.status)
    lines = ['Команда: ' + ' '.join(job.argv),
             'Состояние: ' + state + ' · ' + _clock(seconds) + (' · код ' + str(job.exit_code) if job.exit_code is not None else ''),
             'Номер для агента: ' + job.id + (' · перенесена в фон кликом' if getattr(job, 'adopted', False) else ''),
             'Процесс: ' + str(getattr(job.process, 'pid', '?'))]
    cwd = getattr(job, 'cwd', None)
    if cwd:
        lines.append('Папка: ' + os.fspath(cwd))
    rows = job.peek(PEEK_LINES)
    lines += ['', 'Последние строки вывода (%d):' % len(rows) if rows else 'Вывода пока нет.']
    lines += ['  ' + row for row in rows]
    return '\n'.join(lines)


def open_job(tui, job):
    if tui.pending is not None or tui.picker is not None:
        return False
    from prompt_toolkit.widgets import TextArea
    from .tui import button, dialog
    text = TextArea(text=job_text(job), read_only=True, scrollbar=True, wrap_lines=True, focusable=True,
                    height=lambda: min(max(6, (tui.app.output.get_size().rows if hasattr(tui, 'app') else 30) - 12), 30))

    def refresh():
        if tui.picker is not window:
            return
        text.text = job_text(job)
        tui.app.invalidate()
        loop = getattr(tui, 'loop', None)
        if job.status == 'running' and loop is not None and not loop.is_closed():
            loop.call_later(1.0, refresh)

    def stop():
        import threading
        threading.Thread(target=job.stop, name='unicore-stop-job', daemon=True).start()
        tui._toast('Останавливаю ' + job.command(30), 3)

    def copy():
        rows = job.peek(2000)
        copier = getattr(tui, 'copy_text', None)
        if callable(copier):
            copier('\n'.join(rows), 'вывод команды')

    buttons = []
    if job.status == 'running':
        buttons.append(button('Остановить', handler=stop))
    buttons += [button('Скопировать вывод', handler=copy), button('Закрыть', handler=tui.close_theme_picker)]
    window = dialog(title='Фоновая команда', body=text, buttons=buttons, preferred_width=100, with_background=False)
    tui.picker_kind = 'background'
    tui.picker = window
    tui._picker_floats = window
    tui.app.layout.focus(buttons[-1])
    refresh()
    tui.app.invalidate()
    return True


def workflow_text(tui):
    from . import agents_ui
    flow = _workflow(tui)
    if flow is None:
        return 'Workflow сейчас не работает.'
    head, lanes = flow
    lines = [head, '']
    now = time.monotonic()
    for ident, lane in lanes:
        seen = agents_ui.history(tui, ident)
        seconds = (lane.get('ended') or now) - lane.get('started', now)
        lines.append(agents_ui._role(lane) + ' · ' + (lane.get('lane') or '—') + ' · ' + agents_ui.steps_text(seen['count'])
                     + ' · ' + _clock(seconds))
        lines.append('   ' + agents_ui.status(tui, ident, lane))
        child = (getattr(getattr(tui, 'state', None), 'children', {}) or {}).get(ident) or {}
        goal = ' '.join(str(child.get('goal') or '').split())
        if goal:
            lines.append('   задача: ' + (goal if len(goal) <= 200 else goal[:199] + '…'))
    lines += ['', 'Кнопка с номером — все шаги исполнителя. Ctrl+O — дерево исполнителей под полем ввода.']
    return '\n'.join(lines)


def open_workflow(tui):
    if tui.pending is not None or tui.picker is not None:
        return False
    from prompt_toolkit.widgets import TextArea
    from . import agents_ui
    from .tui import button, dialog
    flow = _workflow(tui)
    if flow is None:
        return False
    text = TextArea(text=workflow_text(tui), read_only=True, scrollbar=True, wrap_lines=True, focusable=True,
                    height=lambda: min(max(6, (tui.app.output.get_size().rows if hasattr(tui, 'app') else 30) - 12), 30))

    def refresh():
        if tui.picker is not window:
            return
        text.text = workflow_text(tui)
        tui.app.invalidate()
        loop = getattr(tui, 'loop', None)
        if loop is not None and not loop.is_closed():
            loop.call_later(1.0, refresh)

    def show(index):
        def go():
            tui.close_theme_picker()
            tui._agents_at = index
            agents_ui.open_detail(tui, index)
        return go

    buttons = [button(str(lane.get('number', index + 1)), handler=show(index))
               for index, (_, lane) in enumerate(flow[1][:6])]
    buttons.append(button('Закрыть', handler=tui.close_theme_picker))
    window = dialog(title='Workflow — что делают исполнители', body=text, buttons=buttons, preferred_width=100,
                    with_background=False)
    tui.picker_kind = 'background'
    tui.picker = window
    tui._picker_floats = window
    tui.app.layout.focus(buttons[0])
    refresh()
    tui.app.invalidate()
    return True


