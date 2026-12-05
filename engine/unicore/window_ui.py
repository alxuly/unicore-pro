"""/window: the context window of the current model — shown, set by the person (512k, 1m), or back to automatic.

The choice is kept per endpoint and model (context_limits.choose), not in the profile: sessions stay resumable,
and every later session of this model plans with it. A server that refuses a request as too long still lowers
it (that limit is real). A local Ollama keeps its own window per model: there /local makes the matching twin.
"""
from urllib.parse import urlsplit

HELP = ('/window — окно сейчас · /window 512k (или 1m, 200000) — задать для этой модели · '
        '/window auto — как у модели')


def _local_ollama(profile):
    parts = urlsplit(profile.base_url or '')
    return parts.hostname in ('127.0.0.1', 'localhost', '::1') and (parts.port or 0) == 11434


def describe(tui):
    from .context_limits import chosen, label, learned
    profile = getattr(getattr(tui.agent, 'provider', None), 'profile', None)
    state = tui.agent.store.path.parent
    mine = chosen(state, profile.base_url, profile.model)
    refused = learned(state, profile.base_url, profile.model)
    effective = tui.agent.effective_window() or profile.context_window
    lines = ['Окно контекста · ' + profile.model + ': ' + label(effective) + ' токенов']
    if mine:
        lines.append('  задано вами: ' + label(mine) + (' · сервер отказывал выше ' + label(refused) + ', поэтому ' + label(effective)
                                                        if refused and refused < mine else ''))
    else:
        lines.append('  по профилю модели: ' + label(profile.context_window)
                     + (' · сервер отказывал выше ' + label(refused) if refused and refused < profile.context_window else ''))
    lines.append('  ответ модели — до ' + label(profile.max_output) + ' из этого окна; сжатие истории — по /compact')
    lines.append(HELP)
    return '\n'.join(lines)


def window_command(tui, argument):
    from .context_limits import choose, label, parse_window
    if tui.agent is None:
        tui.notice('Сначала выберите модель: /models.')
        return True
    profile = getattr(getattr(tui.agent, 'provider', None), 'profile', None)
    if profile is None:
        tui.notice('У этого исполнителя нет своего окна.')
        return True
    text = (argument or '').strip().lower()
    if not text:
        tui.notice(describe(tui))
        return True
    if tui.state.busy:
        tui.notice('/window с числом — после завершения текущей задачи.')
        return True
    state = tui.agent.store.path.parent
    if text in ('auto', 'авто', 'reset', 'сброс'):
        window = None
    else:
        window = parse_window(text)
        if window is None:
            tui.notice('Не понял размер окна. ' + HELP)
            return True
        if window < 16384:
            tui.notice('Окно меньше 16k агенту не подходит: одни его инструкции и инструменты занимают около 6k.')
            return True
    try:
        choose(state, profile.base_url, profile.model, window)
    except OSError as exc:
        tui.notice('Окно не сохранено: ' + str(exc))
        return True
    forget = getattr(tui.agent, 'forget_windows', None)
    if callable(forget):
        forget()
    if window is None:
        tui.notice('Окно: как у модели — ' + label(tui.agent.effective_window() or profile.context_window) + '.')
        return True
    lines = ['Окно ' + label(window) + ' для ' + profile.model + ' — запомнено и для следующих сессий. '
             'Если сервер откажет из-за длины, Unicore сам снизит окно до его предела.']
    if _local_ollama(profile):
        lines.append('Ollama держит окно у каждой модели сама: чтобы модель действительно видела ' + label(window)
                     + ', наберите /local ' + label(window) + ' (сделает двойник с таким окном) и выберите его. '
                     'Иначе Ollama молча обрежет начало разговора. Большое окно требует много памяти.')
    elif window > 4 * profile.context_window:
        lines.append('Это больше, чем заявлено для модели (' + label(profile.context_window) + '). Если сервер столько не '
                     'держит, первый длинный запрос получит отказ, и окно снизится само.')
    tui.notice('\n'.join(lines))
    if hasattr(tui, 'app'):
        tui.app.invalidate()
    return True


CHOICES = (('65536', '64k'), ('131072', '128k'), ('262144', '256k'), ('524288', '512k'), ('1048576', '1M'), ('auto', 'как у модели'))


def open_picker(tui):
    """A click on the context meter in the top bar: the window size in one choice (64k … 1M, or as the model has)."""
    from .tui import button, dialog
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import RadioList
    from prompt_toolkit.layout.dimension import Dimension
    from .context_limits import chosen, label
    if tui.agent is None or getattr(getattr(tui.agent, 'provider', None), 'profile', None) is None:
        tui.notice('Сначала выберите модель: /models.')
        return True
    if tui.picker is not None or tui.pending is not None:
        return True
    if tui.state.busy:
        tui.notice('Окно контекста меняется после завершения текущей задачи. Сейчас: ' + describe(tui).splitlines()[0])
        return True
    profile = tui.agent.provider.profile
    mine = chosen(tui.agent.store.path.parent, profile.base_url, profile.model)
    values = [(value, title + ('   ← сейчас' if (mine and value.isdigit() and int(value) == mine) or (value == 'auto' and not mine) else ''))
              for value, title in CHOICES]
    current = next((value for value, _ in CHOICES if value.isdigit() and mine and int(value) == mine), 'auto')
    choices = RadioList(values=values, default=current)

    def apply():
        value = choices.current_value
        tui.close_theme_picker()
        window_command(tui, value)

    now = describe(tui).splitlines()[0].split(': ', 1)[-1]
    note = Window(FormattedTextControl([('', 'Сейчас: ' + now + '\n'),
                                        ('class:hint', 'Сколько истории модель видит за раз. Больше — дольше помнит разговор, '
                                         'но каждый ответ дороже и медленнее; локальной модели нужно больше памяти.\n')]),
                  height=Dimension(min=4, preferred=5), wrap_lines=True)
    width = max(60, min(90, tui.app.output.get_size().columns - 8))
    tui.picker = dialog(title='Окно контекста · ' + profile.model, body=HSplit([note, choices]), preferred_width=width,
                        with_background=True, buttons=[button('Выбрать', handler=apply),
                                                       button('Сжать историю', handler=lambda: (tui.close_theme_picker(), tui.submit('/compact'))),
                                                       button('Закрыть', handler=tui.close_theme_picker)])
    tui._picker_floats = tui.picker
    tui.app.layout.focus(choices)
    tui.app.invalidate()
    return True
