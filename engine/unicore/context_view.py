"""Bounded saved-context metadata, never reconstruction of a provider request."""
from .goals import GoalStore

MAX_ROWS = 4096
MAX_BODY_BYTES = 65536
ERROR = 'Состав сохранённого контекста недоступен. Ничего не отправлено или изменено.'


class ContextViewError(ValueError):
    pass


def read_context_view(agent, *, session_id, project):
    """Use existing stores only; no constructors, content assembly, or model calls."""
    if not agent._autonomy_gate.acquire(blocking=False):
        raise ContextViewError(ERROR)
    try:
        if agent.session_id != session_id:
            raise ContextViewError(ERROR)
        store, learning = agent.store, agent.learning
        agent._managed_guard()
        if agent.store is not store or agent.learning is not learning:
            raise ContextViewError(ERROR)
        with store._lock:
            row = store._db.execute('SELECT root,parent_id FROM v2_sessions WHERE id=?', (session_id,)).fetchone()
            if row is None or row['root'] != project or row['parent_id'] is not None:
                raise ContextViewError(ERROR)
            # Only small integer tags cross the SQL boundary, never message text.
            rows = store._db.execute('''SELECT CASE
                WHEN length(CAST(body AS BLOB)) > ? THEN 3
                WHEN NOT json_valid(body) THEN 3
                WHEN json_type(body) != 'object' THEN 3
                WHEN (SELECT count(*) FROM json_each(body) WHERE key='role') != 1 THEN 3
                ELSE CASE json_extract(body,'$.role')
                    WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 WHEN 'tool' THEN 2 ELSE 3 END
                END FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT ?''',
                (MAX_BODY_BYTES, session_id, MAX_ROWS + 1)).fetchall()
            goal = GoalStore.view(store, session_id)
            counts = [0, 0, 0, 0]
            for item in rows[:MAX_ROWS]:
                counts[item[0]] += 1
            value = {'session_id': session_id, 'project': project,
                     'counts': counts, 'truncated': len(rows) > MAX_ROWS,
                     'goal_assigned': goal['text'] is not None, 'goal_revision': goal['revision'],
                     'lessons': None, 'preferences': None}
        # Existing controllers only. A custom/unsupported controller is unknown.
        from .learning import Learning
        from .personal_preferences import PersonalPreferences
        if type(learning) is Learning:
            if learning.session_id != session_id or learning.sessions is not store or learning.project != project:
                raise ContextViewError(ERROR)
            if type(learning.enabled) is not bool:
                raise ContextViewError(ERROR)
            value['lessons'] = learning.enabled
            personal = learning.personal
            if type(personal) is PersonalPreferences:
                if personal.store is not learning.lessons or personal.session_id != session_id:
                    raise ContextViewError(ERROR)
                value['preferences'] = personal.enabled
        with store._lock:
            after = store._db.execute('SELECT root,parent_id FROM v2_sessions WHERE id=?', (session_id,)).fetchone()
            if agent.session_id != session_id or after is None or after['root'] != project or after['parent_id'] is not None:
                raise ContextViewError(ERROR)
        agent._managed_guard()
        if agent.store is not store or agent.learning is not learning or agent.session_id != session_id:
            raise ContextViewError(ERROR)
        return value
    finally:
        agent._autonomy_gate.release()


def render_context_view(value, *, session_id, project, pending_import, pending_office):
    """Fixed labels + validated scalars only. Never render arbitrary data/repr."""
    keys = {'session_id','project','counts','truncated','goal_assigned','goal_revision','lessons','preferences'}
    if type(value) is not dict or set(value) != keys or type(value['session_id']) is not str or type(value['project']) is not str or value['session_id'] != session_id or value['project'] != project:
        raise ContextViewError(ERROR)
    counts = value['counts']
    if type(counts) is not list or len(counts) != 4 or any(type(n) is not int or not 0 <= n <= MAX_ROWS for n in counts) or sum(counts) > MAX_ROWS:
        raise ContextViewError(ERROR)
    if any(type(value[k]) is not bool for k in ('truncated','goal_assigned')) or type(value['goal_revision']) is not int or not 0 <= value['goal_revision'] <= 2147483647:
        raise ContextViewError(ERROR)
    if (value['truncated'] and sum(counts) != MAX_ROWS) or (value['goal_assigned'] and value['goal_revision'] == 0):
        raise ContextViewError(ERROR)
    if any(value[k] is not None and type(value[k]) is not bool for k in ('lessons','preferences')) or type(pending_import) is not bool or type(pending_office) is not bool:
        raise ContextViewError(ERROR)
    flag = lambda n: 'недоступно' if n is None else 'включено' if n else 'выключено'
    lines = ['Сохранённый диалог: пользователь — '+str(counts[0])+', ассистент — '+str(counts[1])+', инструменты — '+str(counts[2])+'.',
             'Служебные или не классифицированные записи: '+str(counts[3])+'. Содержимое не показывается.']
    if value['truncated']:
        lines.append('Ограниченный снимок: показаны только первые '+str(MAX_ROWS)+' сохранённых записей; итоговые количества неизвестны.')
    if counts[3]:
        lines.append('Часть записей служебная, слишком большая или не распознана; количества по ролям могут быть неполными.')
    lines += ['Ожидающий импорт: '+('есть' if pending_import else 'нет')+'.',
              'Ожидающий Office-контекст: '+('есть' if pending_office else 'нет')+'.',
              'Ожидающий контекст может быть добавлен только при следующей явно введённой задаче после обычных проверок; эта команда его не отправляет.',
              'Цель: '+('задана' if value['goal_assigned'] else 'не задана')+'; ревизия '+str(value['goal_revision'])+'. Наличие цели не означает активный запуск.',
              'Уроки проекта: '+flag(value['lessons'])+'. Личные предпочтения: '+flag(value['preferences'])+'.',
              'Это настройки механизмов, не список включённой памяти. Выбор уроков и предпочтений зависит от следующей задачи и бюджета; при выключенных уроках предпочтения также не добавляются.',
              'Сохранённая история не равна отправленному контексту: вид запроса может быть сокращён. Эта панель не восстанавливает фактически отправленный prompt и не вычисляет токены или остаток.',
              'Диалог и настройки памяти прочитаны отдельно: они могли измениться между чтениями.',
              'Ничего не отправлено модели. /clear очищает только экран, не эту историю.']
    return '\n\n'.join(lines)
