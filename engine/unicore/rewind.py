"""/rewind: go back to one of your earlier messages — the code, the conversation, or both.

Code: every edit the agent made from that message on is undone, newest first, through the same careful check
as /undo (a file is restored only if it still holds exactly what the agent wrote). The edit log lives in the
private state folder, so this works after a restart too.

Conversation: a new session continues from just before that message, with the message back in the input to
edit and send again. The current session stays untouched in /sessions: nothing is deleted.
"""
import json
import uuid

FORK_EVENTS = ('execution.policy', 'verification.spec_binding')


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ' '.join(part.get('text', '') for part in content if isinstance(part, dict))
    return ''


def checkpoints(tui):
    """[(message index, text)] of the person's messages in this session, newest first."""
    store = tui.agent.store
    with store._lock:
        rows = store._db.execute('SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq', (tui.session_id,)).fetchall()
    points = []
    for index, (body,) in enumerate(rows):
        try:
            message = json.loads(body)
        except ValueError:
            continue
        if message.get('role') == 'user' and index > 0:
            text = _text(message.get('content'))
            marker = 'NEXT EXPLICIT USER TASK (takes precedence over archive):\n'
            if marker in text:
                text = text.split(marker, 1)[1]
            points.append((index, text))
    return list(reversed(points))


def fork_session(store, session_id, cut):
    """A new session holding this one's messages before index `cut`; returns its id."""
    from .sessions import _now
    with store._lock, store._db:
        row = store._db.execute('SELECT root, profile, agent FROM v2_sessions WHERE id=?', (session_id,)).fetchone()
        if row is None:
            raise ValueError('session not found')
        new = uuid.uuid4().hex
        now = _now()
        store._db.execute('INSERT INTO v2_sessions VALUES (?,?,?,?,?,?,?,?)',
                          (new, row[0], row[1], row[2], None, 'completed', now, now))
        bodies = store._db.execute('SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT ?',
                                   (session_id, cut)).fetchall()
        for (body,) in bodies:
            store._db.execute('INSERT INTO v2_messages(session_id,body) VALUES (?,?)', (new, body))
        for kind in FORK_EVENTS:
            for (payload,) in store._db.execute('SELECT payload FROM v2_events WHERE session_id=? AND kind=? ORDER BY seq',
                                                (session_id, kind)).fetchall():
                store._db.execute('INSERT INTO v2_events(session_id,kind,payload,created_at) VALUES (?,?,?,?)',
                                  (new, kind, payload, now))
        store._db.execute('INSERT INTO v2_events(session_id,kind,payload,created_at) VALUES (?,?,?,?)',
                          (new, 'session.forked', json.dumps({'from': session_id, 'messages': cut}), now))
    with store.lease(new):
        pass                  # creates the session's lock file: opening a session goes through it
    return new


def _selection(tui, sid):
    from .session_catalog import discover_sessions
    page = discover_sessions(tui.agent.store.path.parent, project=tui.project, limit=32, query=sid)
    for row in page.rows:
        if row.session_id == sid:
            if row.selection is None:
                raise ValueError(row.reason or 'сессия недоступна')
            return row.selection
    raise ValueError('новая сессия не найдена в списке')


def open_rewind(tui):
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.widgets import TextArea
    from .tui import button, dialog
    from .changes_view import _Scroller
    if tui.state.busy:
        tui.notice('/rewind доступен после завершения текущей задачи.')
        return False
    if tui.agent is None or tui.picker is not None:
        tui.notice('Сначала закройте открытое окно.' if tui.picker is not None else 'Модель не подключена: сессии нет.')
        return False
    try:
        points = checkpoints(tui)
    except Exception:  # noqa: BLE001
        tui.notice('История сессии не читается: /rewind недоступен.')
        return False
    if not points:
        tui.notice('В этой сессии ещё нет ваших сообщений: возвращаться некуда.')
        return False
    log = tui._undo_log()
    width = max(60, tui.app.output.get_size().columns - 10)

    def label(index, text):
        files = log.paths_since(index) if log is not None else []
        line = ' '.join(text.split())
        suffix = ('  · файлы после: ' + ', '.join(files[:3]) + (' …' if len(files) > 3 else '')) if files else ''
        room = max(20, width - 8 - len(suffix))
        return '«' + (line if len(line) <= room else line[:room - 1] + '…') + '»' + suffix

    def publish(panel, focus):
        tui.picker = panel
        tui.app.layout.focus(focus)
        tui.app.invalidate()

    def choose(position):
        index, text = points[position]
        files = log.paths_since(index) if log is not None else []
        later = position                        # messages after this one in the newest-first list
        info = ['Вернуться к сообщению:', '«' + ' '.join(text.split())[:300] + '»', '']
        if files:
            info.append('Код: агент менял после него %d файл(ов): %s.' % (len(files), ', '.join(files[:8]) + (' …' if len(files) > 8 else '')))
            info.append('Файл возвращается, только если в нём сейчас ровно то, что записал агент; команды не отменяются.')
        else:
            info.append('Код: после этого сообщения агент файлы не менял (или правки уже отменены).')
        info.append('Разговор: продолжится в новой сессии с места до этого сообщения (%d ваших сообщений позже уйдут из неё); '
                    'сообщение вернётся в поле ввода. Текущая сессия останется в /sessions.' % later)
        info[-1] = info[-1].replace('(%d ваших сообщений позже уйдут из неё)' % later,
                                    '(ваших сообщений после него: %d — в новой ветке их не будет)' % later)
        body = TextArea(text='\n'.join(info), read_only=True, wrap_lines=True, focusable=False)
        cancel = button('Отмена', handler=tui.close_theme_picker)
        both = button('Код и разговор', handler=lambda: apply(index, text, code=True, talk=True))
        talk = button('Только разговор', handler=lambda: apply(index, text, code=False, talk=True))
        code = button('Только код', handler=lambda: apply(index, text, code=True, talk=False))
        buttons = [cancel] + ([both, talk, code] if files else [talk])
        panel = dialog(title='Откат к точке', body=body, buttons=buttons, with_background=True, preferred_width=min(width, 100))
        publish(panel, buttons[1])

    def apply(index, text, *, code, talk):
        tui.close_theme_picker()
        lines = []
        if code and log is not None:
            restored, skipped = log.undo_since(index)
            if restored:
                lines.append('Возвращено файлов: %d — %s' % (len(restored), ', '.join(restored[:10])))
            for path, reason in skipped[:10]:
                lines.append('Не тронут: %s — %s' % (path, reason))
            if not restored and not skipped:
                lines.append('Возвращать в коде нечего.')
        if not talk:
            tui.notice('\n'.join(lines) or 'Готово.')
            return
        try:
            sid = fork_session(tui.agent.store, tui.session_id, index)
            selection = _selection(tui, sid)
        except Exception as exc:  # noqa: BLE001
            lines.append('Разговор не откатан: ' + str(exc)[:200] + '. Текущая сессия не изменена.')
            tui.notice('\n'.join(lines))
            return
        reason = tui.navigation_blocker()
        prepare = getattr(tui.terminal, 'prepare_navigation', None)
        if reason or not callable(prepare):
            lines.append('Разговор не откатан: ' + (reason or 'этот запуск не поддерживает переход между сессиями') + '.')
            tui.notice('\n'.join(lines))
            return
        try:
            request = prepare('resume', selection, tui.editor.text)
        except Exception:  # noqa: BLE001
            lines.append('Разговор не откатан: новую ветку не удалось открыть. Она есть в /sessions; текущая сессия не изменена.')
            tui.notice('\n'.join(lines))
            return
        request.target_draft = text[:65536]
        if log is not None and getattr(log, 'path', None):
            try:
                import os
                log.branch(os.path.join(os.path.dirname(log.path), sid + '.json'), index)
            except Exception:  # noqa: BLE001 - the new branch then simply starts with an empty edit log
                pass
        try:
            tui.exit_with_draft(result={'navigation': request})
        except BaseException:
            request.close()
            raise

    listing = _Scroller([('', label(index, text)) for index, text in points], selectable=True,
                        on_enter=choose, on_escape=tui.close_theme_picker)
    hint = Window(FormattedTextControl([('class:hint', 'Ваши сообщения, новые сверху · Enter — выбрать точку · Esc — закрыть')]), height=1)
    close = button('Закрыть', handler=tui.close_theme_picker)
    panel = dialog(title='Откат к точке: код и разговор', body=HSplit([hint, listing.window]), buttons=[close],
                   with_background=True, preferred_width=width)
    publish(panel, listing.window)
    return True
