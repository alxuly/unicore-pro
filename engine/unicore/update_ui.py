"""/git-update in the full-screen interface: the setup window (the token typed hidden), the sub-commands, and the
startup check in the background that shows the ОБНОВЛЕНИЕ band. The logic is in update_channel.py.

Nothing here switches versions: /git-update apply only marks a verified release ready; the launcher replaces the
files at the next start, before any of them is in use.
"""
import threading

RESTART_CODE = 75            # the launcher (app/run-unicore.sh) switches in a ready update and starts again
_restart = {'on': False}


def restart_requested():
    return _restart['on']


NOT_HERE = 'Обновления недоступны в управляемой копии и Office-сессии.'


def _managed(tui):
    args = getattr(tui, 'args', None)
    return bool(getattr(args, '_managed_layout', None) or getattr(args, 'managed_office_fresh', False)
                or getattr(args, 'managed_office_resume', False))


def announce_result(tui, result):
    """The band for a newer version; other outcomes of a background check stay quiet."""
    from .update_channel import display, needs_token
    if result and result.get('status') == 'error' and needs_token(result.get('message')):
        return      # no key for a private repository yet: /update asks for it when the person wants it, no band
    if not result or result.get('status') not in ('available', 'staged', 'ready'):
        return
    version = display(result['version'])
    hint = {'available': '/update — установить',
            'staged': 'скачана и проверена · /update — установить',
            'ready': 'установится при следующем запуске'}[result['status']]
    if hasattr(tui, 'announce'):
        tui.announce('update', 'вышла ' + version, hint)


def start_check(tui):
    """Once per start, in a daemon thread: at most every N hours GitHub is asked (update_channel.due)."""
    if _managed(tui) or getattr(tui, '_update_check_started', False):
        return
    tui._update_check_started = True

    def work():
        from .update_channel import background_check
        result = background_check()
        carried = []
        state_dir = getattr(getattr(tui, 'args', None), 'state_dir', None)
        if state_dir:
            try:
                from .self_patch import SelfPatcher
                carried = SelfPatcher(state_dir).carry_over()   # the agent's own code changes survive updates
            except Exception:  # noqa: BLE001 - never breaks the start
                carried = []

        def done():
            if not getattr(getattr(tui, 'state', None), 'closing', False):
                announce_result(tui, result)
                for item in carried:
                    if item.get('banner') and hasattr(tui, 'announce'):
                        tui.announce('selfpatch', 'самоулучшение кода', item['banner'])
                    elif item.get('message'):
                        tui.notice(item['message'])
        tui._dispatch(done)
    threading.Thread(target=work, name='unicore-update-check', daemon=True).start()


def command(tui, arguments):
    """/git-update [sub-command]; slow ones run in a thread and report back in the dialogue."""
    if _managed(tui):
        tui.notice(NOT_HERE)
        return False
    words = arguments.split()
    head = words[0] if words else ''
    if head == 'setup' and len(words) == 1:
        return open_setup(tui)
    from .update_channel import simple_command
    if head in ('check', 'apply'):
        tui.notice('Обновления · ' + ('проверяю GitHub…' if head == 'check' else 'готовлю установку…'))

        def work():
            try:
                ok, text = simple_command(arguments)
                result = None
                if head == 'apply' and ok:
                    from .update_channel import staged_version, install_root
                    result = {'status': 'ready', 'version': staged_version(install_root())}
                if head == 'check' and ok:
                    from .update_channel import load_state, current_version, newer, staged_version, install_root
                    root = install_root()
                    latest = load_state().get('latest') or ''
                    if newer(latest, current_version(root)):
                        staged = staged_version(root)
                        result = {'status': 'staged' if staged == latest else 'available', 'version': latest}
            except Exception as exc:     # noqa: BLE001 — reported, never raised into the interface
                ok, text, result = False, 'Обновления: ошибка ' + type(exc).__name__, None

            def done():
                tui.notice('Обновления · ' + text)
                announce_result(tui, result)
            tui._dispatch(done)
        threading.Thread(target=work, name='unicore-update', daemon=True).start()
        return True
    ok, text = simple_command(arguments)
    tui.notice(text)
    return ok


def open_setup(tui):
    """The setup window: repository, channel, token (hidden). The token goes to the OS key store only."""
    from .tui import button, dialog
    from prompt_toolkit.widgets import TextArea, Label
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from . import update_channel as channel
    settings = channel.load_settings()
    repo = TextArea(multiline=False, height=1, prompt='Репозиторий: ', text=settings['repo'])
    branch = TextArea(multiline=False, height=1, prompt='Канал:       ',
                      text='releases' if settings['channel'] == 'releases' else settings['channel'][7:])
    secret = TextArea(multiline=False, height=1, password=True, prompt='Токен:       ')
    tui.update_setup_fields = (repo, branch, secret)
    status = {'text': 'Токен сейчас: ' + channel.token_where() + '. Пустое поле — оставить как есть.'}
    info = Window(FormattedTextControl(lambda: [('', status['text'])]), height=3, wrap_lines=True)
    busy = {'on': False}

    def close():
        secret.text = ''
        tui.update_setup_fields = None
        tui.close_theme_picker()

    def save(drop=False):
        if busy['on'] or tui.picker is not modal:
            return
        value = secret.text.strip()
        secret.text = ''
        busy['on'] = True
        status['text'] = 'Сохраняю и проверяю канал…'
        tui.app.invalidate()

        def work():
            error, where, result = '', '', None
            try:
                where = channel.configure(repo.text, branch.text, value or None, drop_token=drop)
                result = channel.check()
            except channel.UpdateError as exc:
                error = str(exc)
            except OSError as exc:
                error = 'Не удалось записать настройки (' + type(exc).__name__ + ').'

            def done():
                busy['on'] = False
                if error:
                    if tui.picker is modal:
                        status['text'] = 'Не сохранено: ' + error
                        tui.app.invalidate()
                    return
                if tui.picker is modal:
                    close()
                head = 'Канал обновлений: ' + channel.load_settings()['repo'] + ' · ' + \
                    channel.channel_label(channel.load_settings()['channel'])
                if where:
                    head += '\nТокен сохранён ' + where + '.'
                elif drop:
                    head += '\nТокен удалён.'
                tui.notice('Обновления · ' + head + '\nПроверка: ' + result['message'])
                announce_result(tui, result)
            tui._dispatch(done)
        threading.Thread(target=work, name='unicore-update-setup', daemon=True).start()

    for item in (repo, branch, secret):
        item.buffer.accept_handler = lambda _: save() or True
    body = HSplit([
        Label('Канал обновлений с GitHub. Репозиторий — owner/name. Канал — releases (последний выпуск) или '
              'имя ветки (выпуски этой ветки).\nТокен нужен для приватного репозитория: fine-grained, только этот '
              'репозиторий, Contents: Read-only. Ввод скрыт; токен хранится только в хранилище ключей системы — '
              'не в настройках, журнале, диалоге или памяти.'),
        repo, branch, secret, info])
    modal = dialog(title='Обновления · /git-update setup', body=body,
                   buttons=[button('Сохранить и проверить', handler=save),
                            button('Удалить токен', handler=lambda: save(drop=True)),
                            button('Отмена', handler=close)], with_background=False, preferred_width=88)
    tui.picker = modal
    tui._picker_floats = modal
    tui.app.layout.focus(repo if not settings['repo'] else secret)
    tui.app.invalidate()
    return True


def update_now(tui):
    """/update: (the GitHub key once, if the repository needs one) → download and check → switch → restart."""
    if _managed(tui):
        tui.notice(NOT_HERE)
        return False
    from . import update_channel as channel
    tui.notice('Обновление · проверяю GitHub…')

    def work():
        try:
            root = channel.install_root()
            result = channel.check(root=root, auto='download')
            if result['status'] == 'error' and channel.needs_token(result['message']):
                tui._dispatch(lambda: ask_token(tui))
                return
            if result['status'] == 'none':
                tui._dispatch(lambda: tui.notice('Обновление · ' + result['message']))
                return
            if result['status'] == 'error':
                tui._dispatch(lambda: tui.notice('Обновление не выполнено: ' + result['message']))
                return
            ok, text = channel.apply_command(root)
        except Exception as exc:  # noqa: BLE001 - reported, never raised into the interface
            ok, text = False, 'ошибка ' + type(exc).__name__

        def done():
            if not ok:
                tui.notice('Обновление не выполнено: ' + text)
                return
            from . import update_apply as applier
            root = channel.install_root()
            if root is not None and applier.layout(root) == 'package' and not tui.state.busy:
                version = channel.display(channel.staged_version(root) or '')
                if hasattr(tui, 'announce'):
                    tui.announce('update', 'ставлю ' + version, 'перезапускаю [unicore]…')
                tui.notice('Обновление · ' + version + ' проверена · перезапускаю [unicore]; память и сессии сохраняются.')
                _restart['on'] = True
                threading.Timer(1.5, lambda: tui._dispatch(tui.request_exit)).start()
            else:
                tui.notice('Обновление · ' + text)
        tui._dispatch(done)
    threading.Thread(target=work, name='unicore-update-now', daemon=True).start()
    return True


def ask_token(tui):
    """A small window: the GitHub key, typed hidden, stored in the OS key store; then /update goes on."""
    from .tui import button, dialog
    from prompt_toolkit.widgets import TextArea
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from . import update_channel as channel
    secret = TextArea(multiline=False, height=1, password=True, prompt='Ключ GitHub: ')
    text = ('Обновления приходят из репозитория ' + channel.load_settings()['repo'] + '. Он закрытый: нужен ключ '
            '(fine-grained token, Contents: Read-only). Ключ хранится в системном хранилище ключей и нигде не '
            'показывается.')
    info = Window(FormattedTextControl(lambda: [('', text)]), height=4, wrap_lines=True)

    def close():
        secret.text = ''
        tui.close_theme_picker()

    def save():
        value = secret.text.strip()
        close()
        if not value:
            tui.notice('Обновление отменено: ключ не введён.')
            return
        try:
            settings = channel.load_settings()
            channel.configure(settings['repo'], 'releases', value)
        except channel.UpdateError as exc:
            tui.notice('Ключ не сохранён: ' + str(exc))
            return
        update_now(tui)
    secret.buffer.accept_handler = lambda _: save() or True
    body = HSplit([info, secret])
    modal = dialog(title='Обновление · ключ GitHub', body=body,
                   buttons=[button('Сохранить и обновить', handler=save), button('Отмена', handler=close)],
                   with_background=False, preferred_width=80)
    tui.picker = modal
    tui._picker_floats = modal
    tui.app.layout.focus(secret)
    tui.app.invalidate()
    return True
