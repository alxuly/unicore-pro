"""Display-only session labels. Neither prompt context nor execution authority."""
from contextlib import contextmanager,ExitStack
from dataclasses import dataclass
import hashlib,json,unicodedata,weakref
from pathlib import Path

KIND='session.label.changed'
MAX_EVENT=8192
ERROR='Имя недоступно, изменилось или сессия занята. Обновите просмотр; автоматического повтора нет.'
WRITE_ERROR='Результат сохранения имени не подтверждён. Обновите просмотр перед новой попыткой; запись могла завершиться.'
WARNING='Имя сохраняется локально открытым текстом. Не вводите секреты. Убрать имя означает скрыть текущее имя; старые имена остаются в журнале. Имя не отправляется модели автоматически.'
_ISSUED=weakref.WeakSet()
class LabelError(ValueError):pass

def text(value,*,query=False):
    maximum=128 if query else 80
    try:size=len(value.encode('utf-8')) if type(value) is str else 257
    except UnicodeError:raise LabelError(ERROR) from None
    if type(value) is not str or len(value)>maximum or size>256 or any(unicodedata.category(c).startswith('C') or c in '\u2028\u2029' for c in value):raise LabelError(ERROR)
    if not query and (not value or value!=value.strip()):raise LabelError('Имя: 1–80 символов, до 256 UTF-8 байт, без крайних пробелов и управляющих символов.')
    return value.casefold() if query else value

def _object(pairs):
    value={}
    for k,v in pairs:
        if k in value:raise LabelError(ERROR)
        value[k]=v
    return value

@dataclass(frozen=True)
class LabelState:
    session_id:str
    project:str
    sequence:int
    digest:str
    revision:int
    label:str|None

def parse(payload,size,sid,project,sequence=0):
    if size is None and payload is None:
        if sequence not in (0,None):raise LabelError(ERROR)
        return LabelState(sid,project,0,'',0,None)
    if type(size) is not int or not 0<size<=MAX_EVENT or type(payload) is not str or len(payload.encode('utf-8'))!=size:raise LabelError(ERROR)
    try:
        v=json.loads(payload,object_pairs_hook=_object)
        if type(v) is not dict or set(v)!={'schema_version','session_id','project','revision','label'}:raise ValueError()
        if type(v['schema_version']) is not int or v['schema_version']!=1 or type(v['revision']) is not int or not 1<=v['revision']<=2147483647:raise ValueError()
        if type(v['session_id']) is not str or type(v['project']) is not str or v['session_id']!=sid or v['project']!=project:raise ValueError()
        if v['label'] is not None:text(v['label'])
        return LabelState(sid,project,sequence,hashlib.sha256(payload.encode()).hexdigest(),v['revision'],v['label'])
    except (ValueError,TypeError,RecursionError,UnicodeError):raise LabelError(ERROR) from None

def read(db,sid):
    row=db.execute('SELECT substr(root,1,4097),substr(parent_id,1,257),substr(status,1,129),substr(agent,1,129) FROM v2_sessions WHERE id=?',(sid,)).fetchone()
    if row is None or type(row[0]) is not str or len(row[0].encode())>4096:raise LabelError(ERROR)
    event=db.execute('SELECT seq,length(CAST(payload AS BLOB)),CASE WHEN length(CAST(payload AS BLOB))<=? THEN payload END FROM v2_events WHERE session_id=? AND kind=? ORDER BY seq DESC LIMIT 1',(MAX_EVENT,sid,KIND)).fetchone()
    state=parse(None,None,sid,row[0]) if event is None else parse(event[2],event[1],sid,row[0],event[0])
    return state,row

@dataclass(frozen=True,eq=False)
class LabelView:
    agent:object
    store:object
    state:LabelState
    database_identity:tuple

@contextmanager
def bounded(store):
    acquired=store._lock.acquire(blocking=False)
    if not acquired:raise LabelError(ERROR)
    try:
        prior=store._db.execute('PRAGMA busy_timeout').fetchone()[0]
        store._db.execute('PRAGMA busy_timeout=200')
        try:yield
        finally:store._db.execute('PRAGMA busy_timeout='+str(int(prior)))
    finally:store._lock.release()

def check(agent,store,sid,project):
    from .engine import Agent
    from .managed_workspace import scope_for
    from .sessions import _opened_identity
    if type(agent) is not Agent or agent.store is not store or agent.session_id!=sid or agent._managed_layout is not None or scope_for(Path(project)) is not None or scope_for(store.path) is not None:raise LabelError(ERROR)
    if _opened_identity(store.path)!=store._opened_identity:raise LabelError(ERROR)
    agent._managed_guard()
    state,row=read(store._db,sid)
    if state.project!=project or row[1] is not None or row[3]!='Alpha' or row[2] not in ('pending','completed','failed','cancelled','limited'):raise LabelError(ERROR)
    policy=store._db.execute("SELECT CASE WHEN length(CAST(payload AS BLOB))<=16384 THEN payload END FROM v2_events WHERE session_id=? AND kind='execution.policy' ORDER BY seq DESC LIMIT 1",(sid,)).fetchone()
    try:
        value=json.loads(policy[0],object_pairs_hook=_object)
        source=value['source']
        if type(value.get('schema_version')) is not int or value['schema_version']!=1 or source.get('origin') not in ('general','legacy_unclassified') or source.get('office_binding','missing') is not None:raise ValueError()
    except Exception:raise LabelError(ERROR) from None
    if store._db.execute("SELECT 1 FROM v2_events WHERE session_id=? AND kind IN ('managed.scope','managed.office_claim','managed.office_runtime','managed.office_resume_binding') LIMIT 1",(sid,)).fetchone():raise LabelError(ERROR)
    if store._db.execute("SELECT 1 FROM v2_attempts WHERE session_id=? AND state='active' LIMIT 1",(sid,)).fetchone() or store._db.execute("SELECT 1 FROM v2_actions WHERE session_id=? AND state NOT IN ('completed','closed_without_execution') LIMIT 1",(sid,)).fetchone():raise LabelError(ERROR)
    return state

def view(agent,*,sid,project):
    from .engine import Agent
    if type(agent) is not Agent or not agent._autonomy_gate.acquire(blocking=False):raise LabelError(ERROR)
    try:
        store=agent.store
        with bounded(store):state=check(agent,store,sid,project)
        from .sessions import _opened_identity
        if agent.store is not store or agent.session_id!=sid or _opened_identity(store.path)!=store._opened_identity:raise LabelError(ERROR)
        result=LabelView(agent,store,state,store._opened_identity);_ISSUED.add(result);return result
    except Exception:raise LabelError(ERROR) from None
    finally:agent._autonomy_gate.release()

def change(agent,snapshot,label):
    from .attempts import assert_lease
    from .sessions import _opened_identity
    if label is not None:text(label)
    if type(snapshot) is not LabelView or snapshot not in _ISSUED or snapshot.agent is not agent:raise LabelError(ERROR)
    if not agent._autonomy_gate.acquire(blocking=False):raise LabelError(ERROR)
    store=snapshot.store;started=False;commit_attempted=False
    acquired=False
    try:
        acquired=store._lock.acquire(blocking=False)
        if not acquired:raise LabelError(ERROR)
        with bounded(store):
            if store._db.in_transaction:raise LabelError(ERROR)
            current=check(agent,store,snapshot.state.session_id,snapshot.state.project)
            if current!=snapshot.state or store._opened_identity!=snapshot.database_identity:raise LabelError(ERROR)
            with store.lease(current.session_id) as lease,ExitStack() as guards:
                if agent.resume_guard is not None:guards.enter_context(agent.resume_guard(store,current.session_id,lease))
                store._db.execute('BEGIN IMMEDIATE');started=True
                assert_lease(store,lease)
                latest=check(agent,store,current.session_id,current.project)
                if latest!=snapshot.state:raise LabelError(ERROR)
                if latest.label==label:
                    store._db.rollback();started=False;_ISSUED.discard(snapshot);return latest
                if latest.revision>=2147483647:raise LabelError(ERROR)
                payload={'schema_version':1,'session_id':latest.session_id,'project':latest.project,'revision':latest.revision+1,'label':label}
                store._insert_record(latest.session_id,kind=KIND,payload=payload)
                if _opened_identity(store.path)!=snapshot.database_identity or agent.store is not store or agent.session_id!=latest.session_id:raise LabelError(ERROR)
                commit_attempted=True;store._db.commit();started=False
                result,_=read(store._db,latest.session_id)
                _ISSUED.discard(snapshot);return result
    except Exception:
        _ISSUED.discard(snapshot)
        if started:
            try:store._db.rollback()
            except Exception:pass
        raise LabelError(WRITE_ERROR if commit_attempted else ERROR) from None
    finally:
        if acquired:store._lock.release()
        agent._autonomy_gate.release()

