"""/backup: the project's snapshots (snapshots.py) and the copies of sessions and memory (state_backup.py).

  /backup         the list of snapshots, newest first; Enter → what changed since → «Восстановить проект»
  /backup now     record the project now
  /backup state   copy sessions, memory and settings now, and list the copies (restored from the terminal)
"""
import threading
import time

from .terminal_ui import clean


def _when(stamp):
    import datetime
    moment = datetime.datetime.fromtimestamp(stamp)
    today = datetime.date.today()
    day = ('сегодня' if moment.date() == today else 'вчера' if (today - moment.date()).days == 1 else moment.strftime('%d.%m'))
    return day + ' ' + moment.strftime('%H:%M')


def _snapshots(tui):
    core = tui._core_tools() if callable(getattr(tui, '_core_tools', None)) else None
    return getattr(core, 'snapshots', None)


def open_backup(tui, argument=''):
    from .tui import button, dialog
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import RadioList
    words = (argument or '').split()
    if tui.state.busy:
        tui.notice('/backup — после завершения текущей задачи (снимок перед её правками уже сделан).')
        return True
    if words[:1] == ['state']:
        return _state(tui)
    snapshots = _snapshots(tui)
    if snapshots is None:
        tui.notice('Снимки проекта выключены в этом запуске (управляемая сессия или UNICORE_SNAPSHOTS=0).')
        return True
    if words[:1] == ['now']:
        def work():
            try:
                snapshots.take('снимок вручную')
                tui.notice('Снимок проекта сделан. Список: /backup')
            except Exception as exc:  # noqa: BLE001
                tui.notice('Снимок не сделан: ' + str(exc))
        threading.Thread(target=work, name='unicore-backup', daemon=True).start()
        return True
    if tui.picker is not None:
        tui.notice('Сначала закройте открытое окно.')
        return True
    try:
        rows = snapshots.list(60)
    except Exception as exc:  # noqa: BLE001
        tui.notice('Снимки не читаются: ' + str(exc))
        return True
    head = ('Снимки проекта: делаются сами перед первой правкой или командой каждой задачи (и перед работой исполнителей). '
            'Ловят и то, что меняли команды — этого /undo не видит.')
    if snapshots.disabled:
        head += '\nСейчас выключены: ' + snapshots.disabled
    if not rows:
        tui.notice(head + '\nСнимков ещё нет: первый появится перед первой правкой. Сделать сейчас: /backup now · '
                   'копия сессий и памяти: /backup state')
        return True
    values = [(row['id'], '%-14s %-58s %s' % (_when(row['when']), clean(row['reason'])[:58],
                                              ('файлов: %d' % row['files']) if row['files'] else 'первый'))
              for row in rows]
    choices = RadioList(values=values)

    def preview():
        ident = choices.current_value
        tui.close_theme_picker()
        _preview(tui, snapshots, ident, next(row for row in rows if row['id'] == ident))
    note = Window(FormattedTextControl([('class:hint', head + '\nСтрелки — выбрать · Enter или «Посмотреть» — что изменилось с тех пор.')]),
                  height=3, wrap_lines=True)
    width = max(70, min(120, tui.app.output.get_size().columns - 8))
    tui.picker = dialog(title='Бэкапы · снимки проекта', body=HSplit([note, choices]), preferred_width=width, with_background=True,
                        buttons=[button('Посмотреть', handler=preview), button('Снимок сейчас', handler=lambda: (tui.close_theme_picker(), open_backup(tui, 'now'))),
                                 button('Сессии и память', handler=lambda: (tui.close_theme_picker(), _state(tui))),
                                 button('Закрыть', handler=tui.close_theme_picker)])
    tui._picker_floats = tui.picker
    tui.app.layout.focus(choices)
    tui.app.invalidate()
    return True


def _preview(tui, snapshots, ident, row):
    from .tui import button, dialog
    from prompt_toolkit.widgets import TextArea
    try:
        changes = snapshots.changes_since(ident)
    except Exception as exc:  # noqa: BLE001
        tui.notice('Снимок не читается: ' + str(exc))
        return
    if not changes:
        tui.notice('С момента снимка «' + clean(row['reason'])[:60] + '» (' + _when(row['when']) + ') файлы проекта не менялись.')
        return
    words = {'A': 'удалится (появился позже)', 'D': 'вернётся (был удалён)', 'M': 'вернётся к прежнему виду'}
    listing = '\n'.join('  %s — %s' % (clean(path)[:90], words.get(status[:1], status)) for status, path in changes[:40])
    if len(changes) > 40:
        listing += '\n  … и ещё %d' % (len(changes) - 40)
    body = TextArea(text='Проект к моменту «' + clean(row['reason'])[:70] + '» (' + _when(row['when']) + '):\n' + listing +
                    '\n\nТекущее состояние сначала сохранится отдельным снимком — восстановление можно отменить так же. '
                    'Файлы из .gitignore и похожие на секреты (.env, ключи) не трогаются.',
                    read_only=True, focusable=True, wrap_lines=True, scrollbar=True, height=min(22, 6 + len(changes)))

    def apply():
        tui.close_theme_picker()

        def work():
            try:
                saved, paths = snapshots.restore(ident)
                tui.notice('Проект восстановлен к «' + clean(row['reason'])[:60] + '» · файлов: %d. Прежнее состояние — '
                           'верхний снимок в /backup.' % len(paths))
                refresh = getattr(tui, 'refresh_diff_summary', None)
                if callable(refresh):
                    refresh()
            except Exception as exc:  # noqa: BLE001
                tui.notice('Не восстановлено: ' + str(exc))
        threading.Thread(target=work, name='unicore-restore', daemon=True).start()
    cancel = button('Отмена', handler=tui.close_theme_picker)
    tui.picker = dialog(title='Восстановить проект?', body=body, preferred_width=96, with_background=True,
                        buttons=[cancel, button('Восстановить', handler=apply)])
    tui._picker_floats = tui.picker
    tui.app.layout.focus(cancel)
    tui.app.invalidate()


def _state(tui):
    from . import state_backup
    state = tui.agent.store.path.parent if tui.agent is not None else None
    if state is None:
        tui.notice('Нет сессии: копировать нечего.')
        return True
    tui._toast('Копирую сессии, память и настройки…', 4)

    def work():
        try:
            made = state_backup.make(state, 'вручную')
            rows = state_backup.backups(state)
            lines = ['Копия сделана: ' + made.name, 'Копии (новые сверху, хранятся %d; ещё одна делается сама раз в день):' % state_backup.KEEP]
            lines += ['  %s · %s · %.1f МБ' % (name, time.strftime('%d.%m %H:%M', time.localtime(when)), size / 1024 ** 2)
                      for name, when, size in rows[:8]]
            lines.append('Папка: ' + str(state_backup.root(state)))
            lines.append('Восстановить: закройте Unicore и в терминале — unicore backup restore <имя> '
                         '(прежнее состояние сохранится отдельной копией).')
            tui.notice('\n'.join(lines))
        except Exception as exc:  # noqa: BLE001
            tui.notice('Копия не сделана: ' + str(exc))
    threading.Thread(target=work, name='unicore-state-backup', daemon=True).start()
    return True
