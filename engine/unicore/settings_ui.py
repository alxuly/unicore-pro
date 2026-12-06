"""/settings — one dialog for the knobs (runtime_settings): answer limit and what happens when an answer hits it,
the model's silence timeout, autocompact, the theme and its motion, the font marks (/fonts), how much the reply's tone follows the person's (Адаптивность), how a model that does not answer is retried, the mouse (off: the terminal's own selection and copy), the memory reminder in long conversations.

Enter on a line: a switch flips at once; a number opens a small field («профиль» or empty — back to the profile's).
"""
from __future__ import annotations

from . import runtime_settings as rs


def _profile(tui):
    agent = getattr(tui, 'agent', None)
    provider = getattr(agent, 'provider', None)
    return getattr(provider, 'profile', None)


def rows(tui):
    profile = _profile(tui)
    own_output = getattr(profile, 'max_output', None)
    own_timeout = getattr(profile, 'timeout', None)
    window = getattr(profile, 'context_window', None)
    values = rs.values()
    out = []

    def line(key, title, value, note=''):
        text = title + ': ' + value + ('  · ' + note if note else '')
        out.append((key, text, title + ' ' + key))

    line('secure', 'SECURE — защита компьютера', 'вкл' if values.get('secure') else 'выкл',
         'опасное запрещено, установка и скачивание спрашивают, промпт-инъекции помечены')
    line('secure_pro', 'SECURE PRO — агент как антивирус', 'вкл' if values.get('secure_pro') else 'выкл',
         'Enter — проверить компьютер сейчас')
    line('extreme', 'EXTREME — максимум без раздувания', 'вкл' if values.get('extreme') else 'выкл',
         'чистый контекст, раннее сжатие, память рядом')
    line('rage', 'RAGE — всё, что может модель', 'вкл' if values.get('rage') else 'выкл', 'длинные ответы, до 120 шагов')
    from .temperature import describe as temperature_describe
    line('temperature', 'Температура ответов', temperature_describe(), 'Enter — как у модели → авто → 0.2 → 0.5 → 0.8')
    line('local_power', 'Мощность локальных моделей', 'Максимум — весь компьютер' if values.get('local_power') == 'max' else 'Обычная',
         'Ollama, LM Studio, свой llama.cpp: все ядра, всё на видеокарту, что влезет, высокий приоритет')
    line('max_output', 'Лимит одного ответа (max_output)',
         (str(values['max_output']) + ' токенов' if values['max_output'] else 'из профиля · ' + str(own_output or '?')),
         'модели с рассуждениями тратят часть на размышления')
    line('auto_raise', 'Ответ упёрся в лимит', 'поднять лимит и отправить снова' if values['auto_raise'] else 'показать ошибку',
         'до ' + str(values['output_cap']))
    line('output_cap', 'Потолок автоподъёма', str(values['output_cap']) + ' токенов')
    line('timeout', 'Ожидание ответа модели', (str(int(values['timeout'])) + ' с' if values['timeout'] else
                                                'из профиля · ' + str(int(own_timeout or 60)) + ' с'))
    compactor = getattr(getattr(tui, 'agent', None), 'compaction', None)
    if compactor is not None:
        line('autocompact', 'Автосжатие разговора', compactor.settings.describe_threshold(),
             ('окно ' + str(window // 1000) + 'k') if isinstance(window, int) and window else '')
    line('theme', 'Тема', str(getattr(tui.ui, 'shown_theme', '') or 'unicore'), '/theme — с предпросмотром')
    from .accent import current as accent_current, name as accent_name
    line('accent', 'Цвет акцента', accent_name(accent_current()), 'Enter или клик — следующий цвет; все сразу — в /theme')
    from .typeface import summary as font_summary
    line('fonts', 'Шрифт и значки', font_summary(), '/fonts')
    retry = values.get('retry', 'patient')
    line('retry', 'Если модель не отвечает', {'patient': 'повторять через 15 с, 30 с, 1, 5, 10 и 30 мин',
                                               'quick': 'быстро: 5 повторов за минуту',
                                               'off': 'не повторять — сразу ошибка'}.get(retry, retry),
         'Enter — другой вариант')
    from .tone import describe as tone_describe
    line('adapt', 'Адаптивность тона', tone_describe(), 'Enter — следующий уровень')
    line('mouse', 'Мышь в интерфейсе', 'вкл — колесо, клики, выделение само копирует' if values['mouse'] else
         'выкл — выделяйте и копируйте как обычно в терминале', 'выкл, если копирование не работает (телефон, Termius)')
    line('theme_fx', 'Анимация интерфейса', 'включена' if values['theme_fx'] else 'выключена')
    line('memory_anchor', 'Напоминать память в длинном разговоре', 'да' if values['memory_anchor'] else 'нет',
         'больше 40% окна')
    return out


def open_settings(tui):
    from .terminal_ui import clean
    items = [(key, clean(text), search) for key, text, search in rows(tui)]
    tui._search_dialog(title='Настройки', rows=items, choose=lambda key: choose(tui, key),
                       footer='Enter или клик — изменить. Сохраняется для всех запусков [unicore] и HOST; профиль модели не '
                              'меняется, сессии открываются как прежде.')


def choose(tui, key):
    if key in ('secure', 'extreme', 'rage', 'secure_pro'):
        tui.close_theme_picker()
        if key == 'secure_pro':
            from .secure_pro import command
            command(tui, 'off' if rs.get('secure_pro') else '')
            return
        from importlib import import_module
        import_module('.' + key, __package__).command(tui, 'off' if rs.get(key) else 'on')
        open_settings(tui)
        return
    if key in ('auto_raise', 'theme_fx', 'memory_anchor', 'mouse'):
        rs.set_value(key, not rs.get(key))
        tui.close_theme_picker()
        open_settings(tui)
        return
    if key == 'temperature':
        order = ['model', 'auto', 0.2, 0.5, 0.8]
        current = rs.get('temperature')
        rs.set_value('temperature', order[(order.index(current) + 1) % len(order)] if current in order else 'model')
        tui.close_theme_picker()
        open_settings(tui)
        return
    if key == 'local_power':
        from .local_models import set_power
        tui.close_theme_picker()
        set_power(tui, 'normal' if rs.get('local_power') == 'max' else 'max')
        open_settings(tui)
        return
    if key == 'retry':
        order = ('patient', 'quick', 'off')
        current = rs.get('retry') or 'patient'
        rs.set_value('retry', order[(order.index(current) + 1) % 3 if current in order else 0])
        tui.close_theme_picker()
        open_settings(tui)
        return
    if key == 'adapt':
        from .tone import next_level
        rs.set_value('adapt', next_level())
        tui.close_theme_picker()
        open_settings(tui)
        return
    if key == 'accent':
        from .accent import ACCENTS, choose as accent_choose, current as accent_current
        order = [value for _key, _title, value in ACCENTS]
        now = accent_current()
        accent_choose(order[(order.index(now) + 1) % len(order)] if now in order else order[1])
        tui.close_theme_picker()
        open_settings(tui)
        tui.app.invalidate()
        return
    if key == 'theme':
        tui.close_theme_picker()
        tui.open_theme_picker()
        return
    if key == 'fonts':
        from .fonts_ui import open_fonts
        tui.close_theme_picker()
        open_fonts(tui)
        return
    if key == 'autocompact':
        compactor = tui.agent.compaction
        current = compactor.settings.threshold
        _field(tui, 'Автосжатие разговора', 'Процент окна (50–95) или «off» — только вручную, /compact.',
               'off' if current is None else str(current), lambda text: _autocompact(tui, text))
        return
    current = rs.get(key)
    hints = {'max_output': 'Токенов на один ответ (256–262144). Пусто или «профиль» — как в профиле.',
             'output_cap': 'Больше этого автоподъём не поднимает (1024–262144).',
             'timeout': 'Секунд, сколько модель может молчать (10–3600). Пусто или «профиль» — как в профиле.'}
    titles = {'max_output': 'Лимит одного ответа', 'output_cap': 'Потолок автоподъёма', 'timeout': 'Ожидание ответа модели'}
    _field(tui, titles[key], hints[key], '' if current is None else str(int(current)), lambda text: _number(tui, key, text))


def _number(tui, key, text):
    text = text.strip().lower()
    try:
        if text in ('', 'профиль', 'profile', 'auto') and key in ('max_output', 'timeout'):
            rs.set_value(key, None)
        else:
            rs.set_value(key, int(text))
    except ValueError as exc:
        tui.notice(str(exc) if str(exc) else 'Нужно целое число.')
        return
    tui.close_theme_picker()
    open_settings(tui)


def _autocompact(tui, text):
    from .compact_settings import CompactSettingError
    try:
        tui.agent.compaction.settings.set_threshold(text.strip())
    except CompactSettingError as exc:
        tui.notice(str(exc))
        return
    tui.close_theme_picker()
    open_settings(tui)


def _field(tui, title, hint, value, done):
    from prompt_toolkit.layout import HSplit
    from prompt_toolkit.widgets import Label, TextArea
    from .tui import button, dialog
    field = TextArea(text=value, multiline=False, wrap_lines=False, accept_handler=lambda buffer: (done(field.text), False)[1])
    field.buffer.cursor_position = len(value)           # typing goes after the value; Ctrl+U clears it
    tui.picker = dialog(title=title, body=HSplit([Label(hint), field]),
                        buttons=[button('Сохранить', handler=lambda: done(field.text)),
                                 button('Назад', handler=lambda: (tui.close_theme_picker(), open_settings(tui)))],
                        with_background=True)
    tui._picker_floats = tui.picker
    tui.app.layout.focus(field)
    tui.app.invalidate()


def raise_after_cut(tui, error_text) -> int | None:
    """An answer hit max_output twice in a turn (the turn itself goes on after a cut, engine.py): the next limit for
    this session (not saved: 6.12), or None when it stays as it is."""
    if 'truncated by max_output' not in str(error_text or ''):
        return None
    profile = _profile(tui)
    current = rs.output_limit(getattr(profile, 'max_output', 4096), getattr(profile, 'base_url', None))
    window = getattr(profile, 'context_window', None)
    bigger = rs.raised_limit(current)
    if bigger is None:
        return None
    if isinstance(window, int) and window > 0:
        bigger = min(bigger, max(current, window // 2))
    if bigger <= current:
        return None
    rs.raise_for_session(bigger)          # until the process ends: never above a later, bigger profile for good
    return bigger
