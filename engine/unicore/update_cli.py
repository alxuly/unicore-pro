""
import getpass
import os
import sys

USAGE_EXIT = 2


def _say(text, stream=None):
    print(text, file=stream or sys.stdout, flush=True)


def setup(ask=input, secret=getpass.getpass):
    from . import update_channel as channel
    settings = channel.load_settings()
    _say('Канал обновлений с GitHub. Пустой ответ — оставить как есть.')
    repo = ask('Репозиторий owner/name' + (' [' + settings['repo'] + ']' if settings['repo'] else '') + ': ').strip() \
        or settings['repo']
    current = 'releases' if settings['channel'] == 'releases' else settings['channel'][7:]
    branch = ask('Канал: releases или имя ветки [' + current + ']: ').strip() or current
    _say('Токен для приватного репозитория: fine-grained, Contents: Read-only. Ввод скрыт. Сейчас: '
         + channel.token_where() + '. Пусто — оставить, «-» — удалить.')
    value = secret('Токен: ').strip()
    where = channel.configure(repo, branch, None if value in ('', '-') else value, drop_token=value == '-')
    if where:
        _say('Токен сохранён ' + where + '.')
    result = channel.check()
    _say('Проверка: ' + result['message'])
    return 0 if result['status'] != 'error' else 1


def main(words, *, ask=input, secret=getpass.getpass):
    from . import update_channel as channel
    if os.environ.get('UNICORE_MANAGED_NAMESPACE'):
        _say('[unicore]: обновления недоступны в управляемой копии.', sys.stderr)
        return 1
    words = list(words or [])
    progress = lambda text: _say('… ' + text, sys.stderr)  # noqa: E731
    try:
        if words == ['setup']:
            return setup(ask, secret)
        if words == ['update']:
            ok, text = channel.apply_command(progress=progress)
            if ok and os.environ.get('UNICORE_UPDATE_LAUNCHER') == '1':
                text = 'проверено; лаунчер заменяет файлы…'
            _say(text, None if ok else sys.stderr)
            return 0 if ok else 1
        ok, text = channel.simple_command(' '.join(words), progress=progress)
    except channel.UpdateError as exc:
        _say(str(exc), sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        _say('\nОтменено; настройки не изменены.', sys.stderr)
        return 130
    _say(text, None if ok else sys.stderr)
    return 0 if ok else (USAGE_EXIT if text.startswith('/git-update —') else 1)
