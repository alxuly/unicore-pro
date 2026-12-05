"""The window «Свой сервер llama.cpp» and the /local server commands (llama_server.py does the work).

/local server — the window: program, model file, port, name, parameters, mode (Обычный / Максимум), what to do on
exit, and «Взять из .cmd…» (the script the person already starts the server with). «Сохранить и запустить» starts
and keeps the server and, once it answers, opens /models on it. /local server start|stop|restart|normal|max|log.
"""
import os
import re
import threading

from . import llama_server as L

TITLE = 'llama.cpp · свой сервер'


def _state(tui):
    from .doctor import _state_dir
    return _state_dir(tui)


def keeper(tui):
    state = _state(tui)
    if state is None:
        return None
    item = L.keeper(state)
    if not getattr(item, '_tui_hooked', False):
        item._tui_hooked = True

        def changed(status):
            dispatch = getattr(tui, '_dispatch', None)
            if callable(dispatch):
                dispatch(lambda: _announce(tui, item, status))
        item.listeners.append(changed)
    return item


def _announce(tui, item, status):
    if status == 'ready' and not getattr(item, '_connected_once', False):
        item._connected_once = True
        if not _on_it(tui, item.config):
            connect(tui, item.config)
        else:
            tui._toast('Свой сервер готов: ' + L.alias_for(item.config) + ' · ' + L.MODES[item.config['mode']], 4)
    elif status in ('crashed', 'failed'):
        tui.notice('Свой сервер llama.cpp: ' + item.describe() + (' — ' + item.error if item.error else ''))
    try:
        tui.app.invalidate()
    except Exception:  # noqa: BLE001
        pass


def start_on_open(tui):
    """A window opened: keep the configured server (start it when nothing answers on its port)."""
    item = keeper(tui)
    if item is not None and L.configured(L.load(item.state)):
        item.run()


def _on_it(tui, config):
    agent = getattr(tui, 'agent', None)
    base = str(getattr(getattr(getattr(agent, 'provider', None), 'profile', None), 'base_url', '') or '')
    return ('127.0.0.1:%d' % int(config['port'])) in base or ('localhost:%d' % int(config['port'])) in base


def connect(tui, config):
    """A «llama.cpp · свой сервер» entry in /models with the model under its name; the list opens on it."""
    from .model_catalog import CatalogError, ModelList, add_server, save_cache
    try:
        server = add_server(TITLE, L.url(config) + '/v1', False)
        models = ModelList([L.alias_for(config)])
        size = L.window(config) or (L.props(config).get('default_generation_settings') or {}).get('n_ctx')
        models.windows = {L.alias_for(config): int(size)} if size else {}
        save_cache(tui._models_state_dir(), 'custom:' + server.slug, server.base_url, models)
    except (CatalogError, OSError, ValueError) as exc:
        tui.notice('Свой сервер работает, но в /models не записан: ' + (str(exc) or type(exc).__name__))
        return False
    if tui.picker is None and tui.pending is None and not tui.state.busy:
        tui.open_model_picker(query='', notice='Свой сервер готов. Enter — разговор продолжится на ' + L.alias_for(config) + '.')
        row = next((row for row in tui.models_rows if row.provider == 'custom:' + server.slug and row.kind == 'model'), None)
        if row is not None:
            tui._models_select(row)
    return True


# ------------------------------------------------------------------ the window

def open_setup(tui):
    if tui.picker is not None or tui.pending is not None:
        return False
    from prompt_toolkit.layout import HSplit, VSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import Label, TextArea
    from .tui import button, dialog
    state = _state(tui)
    if state is None:
        tui.notice('Нет папки состояния: свой сервер не настроить.'); return True
    config = L.load(state)
    fields = {}

    def field(key, label, value, hint):
        area = TextArea(text=str(value), multiline=False, height=1)
        fields[key] = area
        return HSplit([Label(label + '  ' + hint, style='class:dim'), area])

    choice = {'mode': config['mode'], 'on_exit': config['on_exit']}

    def mode_text():
        return [('class:dialog.body', 'Режим: '),
                ('class:dialog.body bold' if choice['mode'] == 'normal' else 'class:dim', ' Обычный — компьютер остаётся отзывчивым ',
                 click('mode', 'normal')),
                ('', '  '),
                ('class:dialog.body bold' if choice['mode'] == 'max' else 'class:dim', ' Максимум — вся мощность модели ',
                 click('mode', 'max'))]

    def exit_text():
        return [('class:dialog.body', 'Когда [unicore] закрыт: '),
                ('class:dialog.body bold' if choice['on_exit'] == 'keep' else 'class:dim', ' оставить работать ', click('on_exit', 'keep')),
                ('', '  '),
                ('class:dialog.body bold' if choice['on_exit'] == 'stop' else 'class:dim', ' выключать ', click('on_exit', 'stop'))]

    def click(key, value):
        def handler(mouse_event):
            from prompt_toolkit.mouse_events import MouseEventType
            if mouse_event.event_type != MouseEventType.MOUSE_UP:
                return NotImplemented
            choice[key] = value
            tui.app.invalidate()
            return None
        return handler

    def flip(key, values):
        def go():
            choice[key] = values[(values.index(choice[key]) + 1) % len(values)]
            tui.app.invalidate()
        return go

    example = r'C:\Users\вы\llama-bin\llama-server.exe' if (os.name == 'nt' or L.wsl()) else '~/llama.cpp/build/bin/llama-server'
    body = HSplit([
        Label('[unicore] сам запустит этот сервер, будет держать его и перезапустит, если тот упадёт.'
              + (' Из WSL можно указать программу Windows (C:\\…\\llama-server.exe).' if L.wsl() else '')),
        field('binary', 'Программа llama-server', config['binary'], '(например ' + example + ')'),
        field('model', 'Файл модели .gguf', config['model'], '(первый файл, если модель из нескольких частей)'),
        VSplit([field('port', 'Порт', config['port'], ''), Window(width=2), field('alias', 'Имя модели', L.alias_for(config) if config['model'] else '', '')]),
        field('args', 'Параметры', config['args'], '(-ngl, -c, -fa, -ctk… — как в командной строке)'),
        Window(FormattedTextControl(mode_text), height=1),
        Window(FormattedTextControl(exit_text), height=1),
    ])

    def gather():
        port = fields['port'].text.strip()
        from .local_models import clean_path
        return {'binary': str(clean_path(fields['binary'].text)) if fields['binary'].text.strip() else '', 'model': str(clean_path(fields['model'].text)) if fields['model'].text.strip() else '',
                'port': int(port) if port.isdigit() and 0 < int(port) < 65536 else 8081,
                'alias': fields['alias'].text.strip(), 'args': fields['args'].text.strip(),
                'mode': choice['mode'], 'on_exit': choice['on_exit'], 'enabled': True}

    def fill(found):
        """The fields from a script. Its own -t/-tb are the person's tuning: «Обычный» would cut them to keep the
        computer responsive, so such a script comes in «Максимум», where they stay as written. True when the mode
        changed."""
        for key in ('binary', 'model', 'alias', 'args'):
            if found.get(key) is not None:
                fields[key].text = str(found[key])
        fields['port'].text = str(found.get('port') or 8081)
        own = re.search(r'(^|\s)(-t|--threads|-tb|--threads-batch)(\s|=)', ' ' + str(found.get('args') or '') + ' ')
        if own and choice['mode'] != 'max':
            choice['mode'] = 'max'
            return True
        return False

    def from_script():
        def read(path):
            from .local_models import clean_path
            path = str(clean_path(path))
            try:
                with open(L.local_path(path), encoding='utf-8', errors='replace') as handle:
                    found = L.from_script(handle.read(200_000))
            except OSError as exc:
                tui.notice('Файл не прочитан: ' + str(exc)); return
            if found is None:
                tui.notice('В этом файле нет строки с llama-server.'); return
            open_setup(tui)               # a new window: its own fields (the old ones closed with the old window)
            switched = tui._llama_fill(found)
            tui._toast('Взято из файла: программа, модель, порт, имя и параметры'
                       + (' · режим «Максимум»: ваши -t/-tb остаются как в файле' if switched else ''), 5)
        tui.close_theme_picker()
        from .local_models import _ask
        _ask(tui, 'Файл, которым вы запускаете сервер', 'Путь к .cmd, .bat или .sh со строкой llama-server — возьму из неё '
             'программу, модель, порт, имя и параметры.', read)

    def save_and_start():
        new = gather()
        found = L.problems(new)
        if found:
            tui._toast('Не запустить: ' + '; '.join(found), 6)
            return
        try:
            L.save(state, new)
        except OSError as exc:
            tui.notice('Настройки не записаны: ' + str(exc)); return
        tui.close_theme_picker()
        item = keeper(tui)
        item._connected_once = False

        def work():
            item.config = L.load(state)
            if item.owned and item.process is not None and item.process.poll() is None:
                item.restart()
            item.run()
        threading.Thread(target=work, name='unicore-llama-start', daemon=True).start()
        tui.notice('Свой сервер: ' + L.MODES[new['mode']] + ' · запускаю ' + L.alias_for(new) + ' на порту %d. '
                   'Загрузка большой модели идёт минуты; когда будет готов — откроется /models на нём. Состояние — '
                   'кнопка ◉ вверху.' % new['port'])

    buttons = [button('Сохранить и запустить', handler=save_and_start), button('Взять из .cmd…', handler=from_script),
               button('Режим', handler=flip('mode', ['normal', 'max'])), button('Отмена', handler=tui.close_theme_picker)]
    tui.picker = dialog(title='Свой сервер llama.cpp', body=body, buttons=buttons, with_background=False, preferred_width=100)
    tui._picker_floats = tui.picker
    tui.app.layout.focus(fields['binary'] if not config['binary'] else buttons[0])
    tui.app.invalidate()
    tui._llama_fill = fill            # tests
    return True


def command(tui, words):
    """/local server [start|stop|restart|normal|max|log|status]."""
    state = _state(tui)
    item = keeper(tui)
    if not words:
        return open_setup(tui)
    verb = words[0]
    config = L.load(state) if state is not None else None
    if verb in ('normal', 'max', 'обычный', 'максимум'):
        mode = 'max' if verb in ('max', 'максимум') else 'normal'
        return set_mode(tui, mode)
    if verb == 'log':
        tui.notice('Журнал своего сервера (конец):\n' + (item.log_tail(30) if item else '') or 'пуст'); return True
    if verb == 'status':
        tui.notice('Свой сервер: ' + (item.describe() if item else 'нет') + (' — ' + item.error if item and item.error else ''))
        return True
    if config is None or not L.configured(config):
        return open_setup(tui)
    if verb == 'stop':
        threading.Thread(target=lambda: tui.notice('Свой сервер остановлен.' if item.stop() else
                                                   'Сервер на порту ещё отвечает: похоже, его запустили не здесь.'),
                         name='unicore-llama-stop', daemon=True).start()
        return True
    if verb in ('start', 'restart'):
        def work():
            item.config = L.load(state)
            item.restart() if verb == 'restart' else None
            item.run()
        threading.Thread(target=work, name='unicore-llama-start', daemon=True).start()
        tui._toast('Свой сервер: ' + ('перезапускаю' if verb == 'restart' else 'запускаю'), 3)
        return True
    tui.notice('/local server — настроить · /local server start|stop|restart · /local server normal|max — режим · '
               '/local server log — журнал')
    return True


def set_mode(tui, mode):
    state = _state(tui)
    config = L.load(state)
    if config['mode'] == mode:
        tui._toast('Уже ' + L.MODES[mode], 2)
        return True
    config['mode'] = mode
    try:
        from . import runtime_settings
        runtime_settings.set_value('local_power', mode)     # one power setting for every local model
    except Exception:  # noqa: BLE001
        pass
    try:
        L.save(state, config)
    except OSError as exc:
        tui.notice('Не записано: ' + str(exc)); return True
    item = keeper(tui)
    if L.configured(config):
        def work():
            item.config = L.load(state)
            item.restart()
            item.run()
        threading.Thread(target=work, name='unicore-llama-mode', daemon=True).start()
        tui._toast('Режим «' + L.MODES[mode] + '»: перезапускаю сервер', 4)
    return True
