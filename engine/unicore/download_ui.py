"""«Загрузка модели» — a floating dialog with a live progress bar for a local-model download.

Opened when a GGUF file is confirmed in /models → «Скачать по ссылке Hugging Face» (or /local pull). The
download runs in the background (local_models.pull through Ollama); here we show a bar, percent, gigabytes, speed
and ETA, and let the person «Свернуть» (keep downloading, close the dialog) or «Остановить». While a download is
active, /models carries a row «качается N%» that reopens this dialog, so progress stays visible in the models
window even after свернуть. On success the dialog offers «Выбрать модель».
"""
import time


def state(tui):
    """The live download record, or None when nothing is downloading."""
    record = getattr(tui, '_download', None)
    return record if isinstance(record, dict) and record.get('active') else None


def begin(tui, model):
    """Start tracking a download of `model`. Returns a progress(done, total, status) callback for the puller."""
    record = {'model': model, 'done': 0, 'total': 0, 'status': 'подключаюсь к Ollama…',
              'active': True, 'done_ok': False, 'error': '', 'started': time.monotonic(),
              'speed': 0.0, '_mark_done': 0, '_mark_time': time.monotonic()}
    tui._download = record

    def progress(done, total, status):
        record['done'], record['total'] = int(done or 0), int(total or 0)
        if status:
            record['status'] = status
        now = time.monotonic()
        gap = now - record['_mark_time']
        if gap >= 1.0 and record['done'] >= record['_mark_done']:
            speed = (record['done'] - record['_mark_done']) / gap
            record['speed'] = speed if record['speed'] == 0 else record['speed'] * 0.6 + speed * 0.4
            record['_mark_done'], record['_mark_time'] = record['done'], now
        _invalidate(tui)

    return progress


def finish(tui, error):
    """Mark the download done (error is '' on success). Refreshes the open dialog's buttons."""
    record = getattr(tui, '_download', None)
    if not isinstance(record, dict):
        return
    record['error'] = error or ''
    record['done_ok'] = not error
    record['active'] = False
    if not error and record['total']:
        record['done'] = record['total']
    _dispatch(tui, lambda: _reopen_if_open(tui))


def _invalidate(tui):
    app = getattr(tui, 'app', None)
    if app is not None:
        _dispatch(tui, app.invalidate)


def _dispatch(tui, fn):
    dispatch = getattr(tui, '_dispatch', None)
    if callable(dispatch):
        dispatch(fn)
    else:
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- formatting
def _bar(fraction, width=28):
    fraction = 0.0 if fraction is None else max(0.0, min(1.0, fraction))
    filled = int(round(fraction * width))
    return '[' + '█' * filled + '░' * (width - filled) + ']'


def _eta(done, total, speed):
    if not total or not speed or done >= total:
        return ''
    seconds = (total - done) / speed
    if seconds < 90:
        return '%d с' % int(seconds)
    if seconds < 5400:
        return '%d мин' % round(seconds / 60)
    return '%.1f ч' % (seconds / 3600)


def lines(record):
    done, total = record.get('done', 0), record.get('total', 0)
    fraction = (done / total) if total else None
    rows = [record.get('model', '')]
    rows.append(_bar(fraction) + ('  %d%%' % int(fraction * 100) if fraction is not None else '  …'))
    if total:
        speed = record.get('speed', 0.0)
        tail = '%.2f из %.2f ГБ' % (done / 1024 ** 3, total / 1024 ** 3)
        if speed > 0:
            tail += ' · %.0f МБ/с' % (speed / 1024 ** 2)
        eta = _eta(done, total, speed)
        if eta:
            tail += ' · осталось ~' + eta
        rows.append(tail)
    status = record.get('status', '')
    if record.get('error'):
        rows.append('Не удалось: ' + record['error'])
    elif record.get('done_ok'):
        rows.append('Готово · модель на этом компьютере.')
    elif status:
        rows.append('· ' + status)
    rows.append('')
    if record.get('active'):
        rows.append('Скачивает Ollama. «Свернуть» — закрыть окно, загрузка продолжится; вернуться — /models '
                    'или /local. «Остановить» — прервать.')
    return '\n'.join(rows)


# --------------------------------------------------------------------------- the dialog
def row_label(record):
    """The /models row shown while a download runs: «⤓ model · качается N%»."""
    total = record.get('total', 0)
    pct = (' · качается %d%%' % int(record['done'] * 100 / total)) if total else ' · качается…'
    if record.get('error'):
        pct = ' · не удалось'
    elif record.get('done_ok'):
        pct = ' · готово'
    return '⤓ ' + record.get('model', '') + pct


def open_dialog(tui):
    """Show «Загрузка модели». Reused both at the start and when the /models row reopens it."""
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from .tui import button, dialog
    record = getattr(tui, '_download', None)
    if not isinstance(record, dict):
        return False
    if tui.picker is not None or tui.pending is not None:
        tui.notice('Сначала закройте открытое окно.')
        return False
    body = Window(FormattedTextControl(lambda: [('', lines(getattr(tui, '_download', {}) or {}))]),
                  height=Dimension(min=5, max=10), wrap_lines=True)
    if record.get('done_ok'):
        buttons = [button('Выбрать модель', handler=lambda: _select(tui)),
                   button('Закрыть', handler=tui.close_theme_picker)]
    elif record.get('error'):
        buttons = [button('Закрыть', handler=tui.close_theme_picker)]
    else:
        buttons = [button('Свернуть', handler=tui.close_theme_picker),
                   button('Остановить', handler=lambda: _stop(tui))]
    panel = dialog(title='Загрузка модели', body=HSplit([body]), buttons=buttons, with_background=False,
                   preferred_width=max(56, min(92, tui.app.output.get_size().columns - 10)))
    tui.picker = panel
    tui._picker_floats = panel          # over the conversation, like the model menu
    tui._download_dialog = panel
    tui.app.layout.focus(panel)
    tui.app.invalidate()
    return True


def _reopen_if_open(tui):
    """When the download ends: if the dialog is still on screen, swap its buttons by reopening it; otherwise (it
    was свёрнуто) say the result in one line, so a background download never finishes silently."""
    record = getattr(tui, '_download', None) or {}
    if getattr(tui, '_download_dialog', None) is not None and tui.picker is tui._download_dialog:
        tui.close_theme_picker()
        open_dialog(tui)
    elif tui.picker is None:
        model = record.get('model', 'модель')
        if record.get('error'):
            tui.notice('Загрузка ' + model + ' не удалась: ' + record['error'])
        else:
            tui.notice('Модель ' + model + ' скачана. Выбрать: /models.')


def _stop(tui):
    cancel = getattr(tui, '_local_pull_cancel', None)
    if cancel is not None:
        cancel.set()
    record = getattr(tui, '_download', None)
    if isinstance(record, dict):
        record['status'] = 'останавливаю…'
    tui.notice('Загрузка останавливается.')
    tui.close_theme_picker()


def _select(tui):
    tui.close_theme_picker()
    from .local_models import open_local
    open_local(tui, 'find')          # the list of local models, to pick the freshly downloaded one
