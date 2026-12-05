"""«Состояние модели» (2.12): a button in the top bar, next to the model and its context, and the window it opens.

The button: «◉ 42 ток/с» once an answer was measured (model_speed.py), «◐ модель грузится» while your own
llama.cpp server loads, «✗ сервер» when it fell; else «◉». The window, refreshed every two seconds while open:
the model and its address, your own server (state, mode, uptime, restarts, file), speed (generation and prompt,
last answer and average), graphics cards (load, memory, temperature, power), processor and memory — of Windows
when the server is a Windows program started from WSL. Buttons: Обычный ⇄ Максимум, Перезапустить,
Остановить / Запустить, Журнал, Настроить, Закрыть.
"""
import threading
import time

from . import llama_server as L
from . import machine_stats as M
from . import model_speed


def _keeper(tui):
    from .llama_ui import keeper
    try:
        return keeper(tui)
    except Exception:  # noqa: BLE001 - display only
        return None


def chip(tui):
    item = _keeper(tui)
    status = getattr(item, 'status', 'off') if item is not None else 'off'
    if status in ('starting', 'loading'):
        text = ' ◐ модель грузится '
    elif status in ('crashed', 'failed'):
        text = ' ✗ сервер '
    else:
        speed = model_speed.last().get('generation')
        text = ' ◉ %d ток/с ' % round(speed) if speed else ' ◉ состояние '
    style = 'class:topbar.warn' if status in ('crashed', 'failed') else 'class:topbar.chip'

    def click(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type != MouseEventType.MOUSE_UP:
            return NotImplemented
        open_window(tui)
        return None
    return [('class:topbar', ' '), (style, text, click)]


def _clock(seconds):
    seconds = int(max(0, seconds))
    if seconds < 60:
        return '%d с' % seconds
    if seconds < 3600:
        return '%d мин' % (seconds // 60)
    return '%d ч %d мин' % (seconds // 3600, seconds % 3600 // 60)


def text(tui, machine=None):
    lines = []
    agent = getattr(tui, 'agent', None)
    profile = getattr(getattr(agent, 'provider', None), 'profile', None)
    model = getattr(tui, 'model', '') or getattr(profile, 'model', '')
    lines.append('Модель: ' + str(model) + ('   ' + str(getattr(profile, 'base_url', '')) if profile is not None else ''))
    try:
        from .context_meter import reading
        meter = reading(agent) if agent is not None else None
        if isinstance(meter, dict) and meter.get('window'):
            lines.append('Контекст: %dk из %dk' % ((meter.get('tokens') or 0) // 1000, meter['window'] // 1000))
    except Exception:  # noqa: BLE001
        pass
    item = _keeper(tui)
    config = L.load(item.state) if item is not None else None
    if config is not None and L.configured(config):
        mark = {'ready': '●', 'foreign': '●', 'loading': '◐', 'starting': '◐', 'crashed': '✗', 'failed': '✗', 'stopped': '○'}
        head = 'Свой сервер llama.cpp: %s %s · режим «%s» · порт %d' % (mark.get(item.status, '·'), item.describe(),
                                                                      L.MODES[config['mode']], config['port'])
        if item.since is not None and item.status in ('ready', 'loading', 'starting', 'foreign'):
            head += ' · ' + _clock(time.monotonic() - item.since)
        lines.append('')
        lines.append(head)
        lines.append('   файл: ' + config['model'])
        if item.restarts:
            lines.append('   перезапусков за 15 мин: %d' % len(item.restarts))
        if item.error and item.status in ('crashed', 'failed'):
            lines.append('   ' + item.error)
    speed = model_speed.last()
    lines.append('')
    if speed.get('generation'):
        line = 'Скорость: генерация %.1f ток/с' % speed['generation']
        if speed.get('prompt'):
            line += ' · чтение запроса %.0f ток/с' % speed['prompt']
        lines.append(line)
        detail = '   последний ответ: %d ток.' % (speed.get('tokens') or 0)
        if speed.get('seconds'):
            detail += ' за %.1f с' % speed['seconds']
        if speed.get('cached'):
            detail += ' · из кэша %d ток. запроса' % speed['cached']
        average = model_speed.average()
        if average:
            detail += ' · в среднем %.1f ток/с' % average
        lines.append(detail + ' · ' + str(speed.get('source')))
    else:
        lines.append('Скорость: появится после первого ответа модели.')
    if machine is None:
        lines += ['', 'Компьютер: смотрю…']
        return '\n'.join(lines)
    for card in machine.get('gpus') or []:
        row = 'Видеокарта: ' + card['name']
        lines.append('')
        lines.append(row)
        if card.get('load') is not None:
            lines.append('   загрузка   %s %3.0f%%' % (M.bar(card['load']), card['load']))
        if card.get('memory_total'):
            share = 100.0 * (card.get('memory_used') or 0) / card['memory_total']
            lines.append('   память     %s %.1f / %.1f ГБ' % (M.bar(share), (card.get('memory_used') or 0) / 1024, card['memory_total'] / 1024))
        extra = []
        if card.get('temperature') is not None:
            extra.append('%.0f °C' % card['temperature'])
        if card.get('power') is not None:
            extra.append('%.0f' % card['power'] + (' / %.0f Вт' % card['power_limit'] if card.get('power_limit') else ' Вт'))
        if extra:
            lines.append('   ' + ' · '.join(extra))
    if not machine.get('gpus'):
        lines += ['', 'Видеокарта: не видно (нет nvidia-smi и это не Mac с Apple Silicon)']
    lines.append('')
    lines.append('Процессор (%s): %s %s · потоков %d' % (machine.get('where'), M.bar(machine.get('cpu')),
                                                          '%3.0f%%' % machine['cpu'] if machine.get('cpu') is not None else '—',
                                                          machine.get('cores') or 0))
    memory = machine.get('memory')
    if memory:
        lines.append('Память:     %s %s / %s' % (M.bar(100.0 * memory[0] / memory[1]), M.gb(memory[0]), M.gb(memory[1])))
    from .frames import summary
    drawn = summary()
    if drawn and drawn.get('fps_possible'):
        lines.append('')
        lines.append('Интерфейс: кадр %.0f мс (до %.0f кадров/с) · худший %.0f мс'
                     % (drawn['median_ms'], min(drawn['fps_possible'], 240), drawn['worst_ms']))
    return '\n'.join(lines)


def open_window(tui):
    if tui.picker is not None or tui.pending is not None:
        return False
    from prompt_toolkit.widgets import TextArea
    from .tui import button, dialog
    from . import llama_ui
    item = _keeper(tui)
    config = L.load(item.state) if item is not None else None
    own = config is not None and L.configured(config)
    area = TextArea(text=text(tui), read_only=True, scrollbar=True, wrap_lines=True, focusable=True,
                    height=lambda: max(6, min(area.text.count('\n') + 2, tui.app.output.get_size().rows - 12, 30)))
    latest = {'machine': None, 'busy': False}

    def measure():
        try:
            latest['machine'] = M.snapshot(windows_side=bool(own and L.windows_program(config)))
        except Exception:  # noqa: BLE001 - display only
            latest['machine'] = {'gpus': [], 'cpu': None, 'memory': None, 'where': '?', 'cores': 0}
        finally:
            latest['busy'] = False

    def refresh():
        if tui.picker is not window:
            return
        area.text = text(tui, latest['machine'])
        if not latest['busy']:
            latest['busy'] = True
            threading.Thread(target=measure, name='unicore-machine-stats', daemon=True).start()
        tui.app.invalidate()
        loop = getattr(tui, 'loop', None)
        if loop is not None and not loop.is_closed():
            loop.call_later(2.0, refresh)

    def act(verb):
        def go():
            tui.close_theme_picker()
            llama_ui.command(tui, [verb])
        return go

    buttons = []
    if own:
        other = 'max' if config['mode'] == 'normal' else 'normal'
        buttons.append(button('→ ' + L.MODES[other], handler=lambda: (tui.close_theme_picker(), llama_ui.set_mode(tui, other))))
        buttons.append(button('Перезапустить', handler=act('restart')))
        buttons.append(button('Остановить' if item.status in ('ready', 'loading', 'starting', 'crashed') else 'Запустить',
                              handler=act('stop' if item.status in ('ready', 'loading', 'starting', 'crashed') else 'start')))
        buttons.append(button('Журнал', handler=act('log')))
    buttons.append(button('Свой сервер…' if not own else 'Настроить', handler=lambda: (tui.close_theme_picker(), llama_ui.open_setup(tui))))
    buttons.append(button('Закрыть', handler=tui.close_theme_picker))
    window = dialog(title='Состояние модели', body=area, buttons=buttons, preferred_width=96, with_background=False)
    tui.picker_kind = 'model-state'
    tui.picker = window
    tui._picker_floats = window
    tui.app.layout.focus(buttons[-1])
    refresh()
    return True
