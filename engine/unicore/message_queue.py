"""Messages typed while the agent works: kept in order and sent one by one after the answer.

Enter during a running task used to answer «wait or press Ctrl-C» and keep the text in the input. Now the text
waits in a queue (at most LIMIT messages), the status line shows how many wait, and the first one is sent as soon
as the answer ends well. A failed or stopped answer sends nothing: the queued text goes back to the input, so the
person decides. ↑ in an empty input takes the queue back for editing at any time. Enter in an empty input sends the
first queued message at once: the running answer is stopped for it (send_now).

Every queued message has three buttons on its row above the input (1.12, view_ui.queue_fragments):
✎ — back into the input to edit (edit);
▸ — as soon as possible: the agent gets it after the step it is doing now, without stopping the answer — the engine
    takes it between two model requests (take_asap → Agent.steer_source) and it stays in the history in that place;
    if the answer ends first, it goes first right after (asap);
↑ — now: the running answer stops and this message goes at once (now).
"""
import threading

LIMIT = 10
_lock = threading.Lock()


class Queued(str):
    """A queued message; asap — to be given to the agent after its current step."""
    asap = False


def items(tui):
    return list(_items(tui))


def _items(tui):
    items = tui.__dict__.get('_message_queue')
    if items is None:
        items = tui.__dict__['_message_queue'] = []
    return items


def pending(tui):
    return len(tui.__dict__.get('_message_queue') or ())


def offer(tui, value, command, skill_request, shown):
    """Queue a message typed while a task runs; True when it was queued (the input may be cleared)."""
    if not getattr(tui.state, 'busy', False) or tui.pending is not None or tui.state.closing:
        return False
    if shown is not None or getattr(tui, 'agent', None) is None or getattr(tui, 'claude_selected', False):
        return False
    if command.startswith('/') and skill_request is None:
        return False                    # local commands still wait: they act on the running session
    items = _items(tui)
    if len(items) >= LIMIT:
        tui._toast('В очереди уже %d сообщений — дождитесь ответа. Ввод сохранён.' % LIMIT, 4)
        return False
    with _lock:
        items.append(Queued(value))
    tui._toast(('В очереди (%d): уйдёт после ответа · ▸ — после текущего шага · ↑ — сейчас · ✎ — изменить'
                % len(items)), 6)
    return True


def _at(tui, index):
    queue = _items(tui)
    return queue[index] if 0 <= index < len(queue) else None


def edit(tui, index):
    """✎: this message back into the input (after what is typed there); it leaves the queue."""
    with _lock:
        value = _at(tui, index)
        if value is None:
            return False
        _items(tui).pop(index)
    current = tui.editor.text
    tui.editor.text = '\n\n'.join(([current] if current.strip() else []) + [str(value)])
    tui.editor.buffer.cursor_position = len(tui.editor.text)
    try:
        tui.app.layout.focus(tui.editor)
    except Exception:  # noqa: BLE001 - focus is a convenience
        pass
    tui._toast('Сообщение в поле ввода — поправьте; Enter снова поставит его в очередь', 5)
    tui.app.invalidate()
    return True


def asap(tui, index):
    """▸: after the agent's current step, without stopping the answer; again ▸ — back to «after the answer»."""
    with _lock:
        queue = _items(tui)
        value = _at(tui, index)
        if value is None:
            return False
        queue.pop(index)
        marked = Queued(value)
        marked.asap = not value.asap
        queue.insert(sum(1 for item in queue if item.asap), marked)       # after the other ▸, before the rest
    tui._toast('Уйдёт агенту после текущего шага — ответ не прерывается' if marked.asap
               else 'Уйдёт после ответа', 5)
    tui.app.invalidate()
    return True


def now(tui, index):
    """↑: stop the running answer; this message goes at once."""
    with _lock:
        queue = _items(tui)
        value = _at(tui, index)
        if value is None:
            return False
        queue.insert(0, queue.pop(index))
    return send_now(tui)


def take_asap(tui):
    """The engine, between two model requests: the ▸ messages, in order (they leave the queue)."""
    with _lock:
        queue = _items(tui)
        taken = []
        while queue and queue[0].asap:
            taken.append(str(queue.pop(0)))
    if taken:
        try:
            tui._dispatch(tui.app.invalidate)
        except Exception:  # noqa: BLE001 - a redraw is cosmetic
            pass
    return taken


def send_now(tui):
    """Enter in an empty input while messages wait: stop the running answer, then the first one goes out."""
    if not pending(tui) or not getattr(tui.state, 'busy', False) or tui.pending is not None or tui.state.closing:
        return False
    tui.__dict__['_queue_now'] = True
    tui.cancel()
    tui._toast('Останавливаю ответ — сообщение из очереди уйдёт сразу', 5)
    return True


def status(tui):
    count = pending(tui)
    return ('В очереди: %d · ' % count) if count else ''


def take_back(tui, notice=None):
    """Put every queued message back into the input, after what is already typed. True if there were any."""
    items = tui.__dict__.pop('_message_queue', None) or []
    if not items:
        return False
    current = tui.editor.text
    tui.editor.text = '\n\n'.join(([current] if current.strip() else []) + items)
    tui.editor.buffer.cursor_position = len(tui.editor.text)
    if notice:
        tui.notice(notice)
    return True


def after_turn(tui, ok):
    """Called when an answer ends. Sends the next queued message if the answer ended well; True if one was sent."""
    now = bool(tui.__dict__.pop('_queue_now', False))      # the person asked for it: a stopped answer is the plan
    if not pending(tui):
        return False
    if now and not ok and not getattr(tui, 'recovery_pending', False):
        ok = True
    if not ok or tui.picker is not None or tui.pending is not None:
        take_back(tui, 'Сообщения из очереди не отправлены и возвращены в поле ввода: ответ завершился не штатно.'
                  if not ok else 'Сообщения из очереди возвращены в поле ввода: сначала закройте открытое окно.')
        return False
    with _lock:
        value = _items(tui).pop(0)

    def send():
        if tui.state.busy or tui.state.closing:
            _items(tui).insert(0, value)
            return
        if tui.submit(value):
            remember = getattr(tui, '_remember_prompt', None)
            if callable(remember):
                remember(value)
            tui._follow = True
            tui._refresh_transcript()
        else:
            _items(tui).insert(0, value)
            take_back(tui)
    tui._dispatch(send)
    return True
