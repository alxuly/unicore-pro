"""/sync in the terminal: the same sync with the person's other devices as unicore pro's «Устройства» (sync.py)."""
from __future__ import annotations

import threading

HELP = ('Синхронизация с другим устройством по Tailscale (сессии, память, навыки):\n'
        '  1. На другом устройстве включите «Удалённый доступ» (unicore remote) — там появится код из 6 цифр.\n'
        '  2. Здесь: /sync add <адрес в Tailscale> <код>   например: /sync add macbook 123456\n'
        '  3. /sync — синхронизировать (с единственным устройством) или /sync <номер>.\n'
        '  /sync forget <номер> — забыть устройство.')
COPY, MERGE, SKIP = 'Оставить обе версии (копия с пометкой устройства)', 'Слить в одну (общее начало + оба продолжения)', 'Пропустить пока'


def _state(ui):
    return ui.terminal.ui.state_dir


def _list(peers):
    if not peers:
        return 'Устройств для синхронизации пока нет.\n' + HELP
    lines = ['Устройства для синхронизации:']
    for number, item in enumerate(peers, 1):
        lines.append('  %d. %s (%s) — %s%s' % (number, item.get('name'), item.get('kind'), item.get('address'),
                                              '' if not item.get('synced') else ', синхронизировано'))
    return '\n'.join(lines) + '\n/sync <номер> — синхронизировать; /sync forget <номер> — забыть.'


def report_text(report):
    here, there = report.get('here') or {}, report.get('there') or {}
    parts = []
    for name, side in (('сюда', here), ('туда', there)):
        bits = ['%s %d' % (label, side.get(key)) for key, label in
                (('added', 'новых'), ('replaced', 'обновлено'), ('copied', 'копий'), ('merged', 'слито')) if side.get(key)]
        if side.get('memory'):
            bits.append('память +%d' % side['memory'])
        if side.get('skills'):
            bits.append('навыков +%d' % side['skills'])
        if bits:
            parts.append(name + ': ' + ', '.join(bits))
    plan = report.get('plan') or {}
    if plan.get('busy'):
        parts.append('открытую сейчас сессию не трогаю — откройте другую (/new) и повторите /sync')
    return 'Синхронизировано с %s. %s' % ((report.get('peer') or {}).get('name', 'устройством'),
                                       '; '.join(parts) if parts else 'Всё уже одинаково.')


def command(ui, arguments):
    from . import sync
    state = _state(ui)
    words = (arguments or '').split()
    peers = sync.public_peers(state)

    def say(text):
        ui._dispatch(lambda: ui.notice(text))

    def background(work):
        def run():
            try:
                say(work())
            except ValueError as exc:
                say('Синхронизация: ' + str(exc))
            except Exception as exc:  # noqa: BLE001 - the window stays
                say('Синхронизация не удалась: %s: %s' % (type(exc).__name__, str(exc)[:300]))
        threading.Thread(target=run, name='unicore-sync', daemon=True).start()
        return True

    if words[:1] == ['add']:
        if len(words) < 3:
            ui.notice(HELP)
            return True
        ui.notice('Соединяюсь с %s…' % words[1])
        return background(lambda: 'Соединено: %s. Теперь /sync — синхронизировать.' % sync.pair(state, words[1], words[2])['name'])
    if words[:1] == ['forget']:
        try:
            item = peers[int(words[1]) - 1]
        except (IndexError, ValueError):
            ui.notice(_list(peers))
            return True
        sync.forget(state, item['id'])
        ui.notice('Забыто: ' + item.get('name', ''))
        return True
    if not peers or words[:1] in (['list'], ['help']):
        ui.notice(_list(peers))
        return True
    if words:
        try:
            peer = peers[int(words[0]) - 1]
        except (IndexError, ValueError):
            ui.notice(_list(peers))
            return True
    elif len(peers) == 1:
        peer = peers[0]
    else:
        ui.notice(_list(peers))
        return True
    busy = {ui.session_id} if getattr(ui, 'session_id', None) else set()
    ui.notice('Сверяю сессии с %s…' % peer.get('name'))

    def work():
        steps = sync.remote_plan(state, peer['id'], busy=busy)
        default = 'copy'
        conflicts = steps.get('conflict') or []
        if conflicts:
            names = ', '.join('«%s»' % (item['title'][:40]) for item in conflicts[:4]) + (' …' if len(conflicts) > 4 else '')
            answers = ui.ask_questions([{
                'question': 'Продолжены на обоих устройствах (%d): %s. Что с ними сделать?' % (len(conflicts), names),
                'header': 'Синхронизация', 'options': [COPY, MERGE, SKIP], 'multiple': False}])
            chosen = ((answers or [None])[0] or {}).get('chosen') or []
            chosen = chosen[0] if isinstance(chosen, list) and chosen else chosen
            if answers is None:
                return 'Синхронизация отменена.'
            default = {COPY: 'copy', MERGE: 'merge', SKIP: 'skip'}.get(chosen, 'copy')
        return report_text(sync.run(state, peer['id'], default=default, busy=busy,
                                    projects=[str(ui.project)] if getattr(ui, 'project', None) else []))
    return background(work)
