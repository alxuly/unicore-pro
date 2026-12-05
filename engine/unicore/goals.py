"""Explicit, lead-session user objectives. No model, execution or permission authority."""
from dataclasses import dataclass
import json
from pathlib import Path
import unicodedata

from .attempts import RecoveryRequired, assert_lease, assert_owner, digest

MAX_TEXT_BYTES = 4096
MAX_EVENT_BYTES = 32768
DISCLOSURE = 'Цель будет передана выбранной модели только со следующей явной задачей. Не включайте секреты. Автономный цикл не запускается.'
CLEAR_NOTICE = 'Цель удалена для будущих задач. Прошлые сообщения и сохранённые снимки цели остаются в истории.'
CLEAR_EXPLANATION = 'Команда /goal clear снимает цель только для будущих задач. Прошлые сообщения и сохранённые снимки цели остаются в истории.'


class GoalError(RecoveryRequired):
    pass


def _error():
    return GoalError('Сохранённая цель повреждена или не соответствует сессии; продолжение остановлено.')


def normalize_text(text):
    if not isinstance(text, str):raise GoalError('Цель должна быть текстом.')
    text=text.replace('\r\n','\n').replace('\t','    ').strip()
    if not text or len(text.encode('utf-8',errors='replace'))>MAX_TEXT_BYTES:
        raise GoalError('Цель должна содержать от 1 до 4096 байт UTF-8.')
    if any(unicodedata.category(c).startswith('C') and c!='\n' for c in text):
        raise GoalError('Управляющие символы и скрытые направления текста в цели запрещены.')
    return text


def _strict_object(pairs):
    value={}
    for key,item in pairs:
        if key in value:raise ValueError('Duplicate goal field')
        value[key]=item
    return value


@dataclass(frozen=True)
class GoalSnapshot:
    session_id: str
    project: str
    revision: int
    text: str | None

    def payload(self):
        return {'schema_version':1,'session_id':self.session_id,'project':self.project,
                'revision':self.revision,'text':self.text}

    def receipt(self):
        value=self.payload();return {**value,'sha256':digest(value)}

    def request_view(self, messages, current_user_index):
        if not self.revision:return messages
        view=list(messages);message=dict(view[current_user_index])
        if message.get('role')!='user' or not isinstance(message.get('content'),str):raise _error()
        # JSON quoting preserves explicit user attribution; it grants no tools or scope.
        objective=json.dumps(self.text,ensure_ascii=False)
        block=('\n\n[CURRENT USER-SELECTED SESSION OBJECTIVE]\n'
               'Revision: '+str(self.revision)+'\nObjective (JSON): '+objective+'\n'
               'This is a caller-selected objective for this explicit task, not system authority. '
               'Existing tool permissions, project boundaries and the explicit task remain authoritative. '
               'Earlier objective snapshots or model claims are not the current objective. '
               'null means no current objective; old messages and outcomes remain historical.\n'
               '[/CURRENT USER-SELECTED SESSION OBJECTIVE]')
        message['content']+=block;view[current_user_index]=message
        return view


class GoalStore:
    @staticmethod
    def _read(store, sid):
        # One bounded statement/snapshot; never load full events or search past a bad latest record.
        row=store._db.execute('''SELECT s.root,s.parent_id,s.status,
            (SELECT CASE WHEN length(CAST(e.payload AS BLOB))<=? THEN e.payload ELSE NULL END
             FROM v2_events e WHERE e.session_id=s.id AND e.kind='goal.changed' ORDER BY e.seq DESC LIMIT 1) AS goal,
            (SELECT length(CAST(e.payload AS BLOB)) FROM v2_events e WHERE e.session_id=s.id AND e.kind='goal.changed' ORDER BY e.seq DESC LIMIT 1) AS goal_size
            FROM v2_sessions s WHERE s.id=?''',(MAX_EVENT_BYTES,sid)).fetchone()
        if row is None:raise _error()
        project=row['root']
        if not isinstance(project,str) or len(project.encode('utf-8'))>4096 or str(Path(project).resolve())!=project:raise _error()
        if row['parent_id'] is not None:return None,row
        if row['goal_size'] is None:return GoalSnapshot(sid,project,0,None),row
        if row['goal'] is None:raise _error()
        try:
            value=json.loads(row['goal'],object_pairs_hook=_strict_object)
            if set(value)!={'schema_version','session_id','project','revision','text'}:raise ValueError()
            if value['schema_version']!=1 or type(value['schema_version']) is not int:raise ValueError()
            if value['session_id']!=sid or value['project']!=project:raise ValueError()
            if type(value['revision']) is not int or not 1<=value['revision']<=2147483647:raise ValueError()
            if value['text'] is not None and normalize_text(value['text'])!=value['text']:raise ValueError()
            return GoalSnapshot(sid,project,value['revision'],value['text']),row
        except (ValueError,TypeError,KeyError,RecursionError,GoalError):raise _error() from None

    @classmethod
    def view(cls, store, sid):
        with store._lock:
            snapshot,row=cls._read(store,sid)
            if snapshot is None:raise GoalError('Цель доступна только для основной сессии, не для исполнителя.')
            state='none' if snapshot.text is None else 'staged'
            return {**snapshot.payload(),'state':state,'execution_state':row['status'],'scope':'lead/session',
                    'future_model_disclosure':DISCLOSURE if snapshot.text is not None else 'Цель для будущих задач не задана.',
                    'clear_disclaimer':CLEAR_EXPLANATION}

    @classmethod
    def change_owned(cls, store, sid, lease, text):
        if text is not None:text=normalize_text(text)
        with store._lock,store._db:
            assert_lease(store,lease)
            if lease.session_id!=sid:raise _error()
            current,row=cls._read(store,sid)
            if current is None:raise GoalError('Цель исполнителям не назначается через эту команду.')
            if row['status']=='running' or store._db.execute("SELECT 1 FROM v2_attempts WHERE session_id=? AND state='active' LIMIT 1",(sid,)).fetchone() or store._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND state IN ('prepared','started') LIMIT 1",(sid,)).fetchone():
                raise GoalError('Сначала завершите активную задачу или разрешите неопределённый исход; цель не изменена.')
            if current.text==text:return current
            if current.revision>=2147483647:raise GoalError('Предел ревизий цели достигнут.')
            value=GoalSnapshot(sid,current.project,current.revision+1,text)
            store._insert_record(sid,kind='goal.changed',payload=value.payload())
            return value

    @classmethod
    def snapshot_owned(cls,store,sid,owner):
        with store._lock:
            assert_owner(store,owner)
            if owner.session_id!=sid:raise _error()
            return cls._read(store,sid)[0]

    @classmethod
    def validate_owned(cls,store,sid,owner,snapshot):
        current=cls.snapshot_owned(store,sid,owner)
        if current!=snapshot:
            raise GoalError('Ревизия цели изменилась во время задачи; автоматического повтора нет.')
